// FarmBot 7 Dedicated Native C++ D3D11 Capture + GPU Scale + Native NVENC Worker
//
// Zero Python pixel copies, zero cv2.cvtColor, zero FFmpeg stdin pipe!
// - Same-adapter monitors (e.g. RTX HDMI Monitor 2): 100% GPU-to-GPU zero-copy
//   DXGI Desktop Duplication -> D3D11 GPU shader scale -> Native nvEncodeAPI64.dll!
// - Cross-adapter Optimus monitors (e.g. Intel UHD Laptop Screen): Direct DXGI
//   staging -> RTX D3D11 dynamic upload -> Native NVENC (zero Python/NumPy/FFmpeg overhead).
// - True 0-restart instant on-demand IDR keyframes via stdin JSON {"cmd":"idr"}.
// - Live bitrate reconfiguration via stdin JSON {"cmd":"bitrate","kbps":N}.
//
// Build (LLVM-MinGW x86_64):
//   x86_64-w64-mingw32-clang++ -O3 -std=c++17 farmbot7_nvenc.cpp -o ../bin/farmbot7_nvenc.exe ^
//       -Ithird_party -ld3d11 -ldxgi -ld3dcompiler -lwinmm -luser32 -static-libgcc -static-libstdc++

#define NOMINMAX
#define WIN32_LEAN_AND_MEAN
#define _WIN32_WINNT 0x0A00
#include <windows.h>
#include <mmsystem.h>
#include <d3d10.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <d3dcompiler.h>
#include <wrl/client.h>

#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <fcntl.h>
#include <io.h>
#include <iostream>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "nvEncodeAPI.h"

using Microsoft::WRL::ComPtr;

// -------------------- Helpers --------------------

static int64_t now_us() {
    static LARGE_INTEGER freq = []() {
        LARGE_INTEGER f;
        QueryPerformanceFrequency(&f);
        return f;
    }();
    LARGE_INTEGER c;
    QueryPerformanceCounter(&c);
    return (c.QuadPart * 1000000LL) / freq.QuadPart;
}

static std::string wide_to_utf8(const wchar_t* ws) {
    if (!ws || !ws[0]) return "";
    int len = WideCharToMultiByte(CP_UTF8, 0, ws, -1, nullptr, 0, nullptr, nullptr);
    if (len <= 1) return "";
    std::string out(len - 1, '\0');
    WideCharToMultiByte(CP_UTF8, 0, ws, -1, &out[0], len, nullptr, nullptr);
    return out;
}

static std::string json_escape(const std::string& s) {
    std::string o;
    o.reserve(s.size() + 8);
    for (unsigned char c : s) {
        if (c == '\\') o += "\\\\";
        else if (c == '"') o += "\\\"";
        else if (c >= 0x20) o.push_back((char)c);
    }
    return o;
}

static std::mutex g_stderr_mtx;
static void emit_json(const std::string& line) {
    std::lock_guard<std::mutex> lk(g_stderr_mtx);
    std::fwrite(line.data(), 1, line.size(), stderr);
    std::fwrite("\n", 1, 1, stderr);
    std::fflush(stderr);
}

static void emit_error(const std::string& msg) {
    emit_json(std::string("{\"type\":\"error\",\"error\":\"") + json_escape(msg) + "\"}");
}

// Write one framed Access Unit to binary stdout:
//   [4B len][1B flags][4B pts_ms][2B cap_10us][2B enc_10us][payload...]
static bool write_au_packet(const uint8_t* data, uint32_t len, uint8_t flags,
                            uint32_t pts_ms, uint16_t cap_10us, uint16_t enc_10us) {
    uint8_t hdr[13];
    hdr[0] = (uint8_t)((len >> 24) & 0xFF);
    hdr[1] = (uint8_t)((len >> 16) & 0xFF);
    hdr[2] = (uint8_t)((len >> 8) & 0xFF);
    hdr[3] = (uint8_t)(len & 0xFF);
    hdr[4] = flags;
    hdr[5] = (uint8_t)((pts_ms >> 24) & 0xFF);
    hdr[6] = (uint8_t)((pts_ms >> 16) & 0xFF);
    hdr[7] = (uint8_t)((pts_ms >> 8) & 0xFF);
    hdr[8] = (uint8_t)(pts_ms & 0xFF);
    hdr[9] = (uint8_t)((cap_10us >> 8) & 0xFF);
    hdr[10] = (uint8_t)(cap_10us & 0xFF);
    hdr[11] = (uint8_t)((enc_10us >> 8) & 0xFF);
    hdr[12] = (uint8_t)(enc_10us & 0xFF);

    if (std::fwrite(hdr, 1, sizeof(hdr), stdout) != sizeof(hdr)) return false;
    if (len > 0 && std::fwrite(data, 1, len, stdout) != len) return false;
    std::fflush(stdout);
    return true;
}

// -------------------- Monitor Enumeration (matches fast_capture.list_monitors order) --------------------

struct MonitorDesc {
    std::wstring deviceName;
    RECT rect{};
    bool primary = false;
};

static BOOL CALLBACK enum_mon_cb(HMONITOR hMon, HDC, LPRECT, LPARAM lParam) {
    auto* list = reinterpret_cast<std::vector<MonitorDesc>*>(lParam);
    MONITORINFOEXW mi{};
    mi.cbSize = sizeof(mi);
    if (GetMonitorInfoW(hMon, &mi)) {
        MonitorDesc d;
        d.deviceName = mi.szDevice;
        d.rect = mi.rcMonitor;
        d.primary = (mi.dwFlags & MONITORINFOF_PRIMARY) != 0;
        list->push_back(d);
    }
    return TRUE;
}

static std::vector<MonitorDesc> list_win32_monitors() {
    std::vector<MonitorDesc> mons;
    EnumDisplayMonitors(nullptr, nullptr, enum_mon_cb, reinterpret_cast<LPARAM>(&mons));
    // Sort primary first, then by x,y (matching fast_capture.py ordering!)
    std::vector<MonitorDesc> sorted;
    for (auto& m : mons) if (m.primary) sorted.push_back(m);
    for (auto& m : mons) if (!m.primary) sorted.push_back(m);
    return sorted;
}

// -------------------- D3D11 GPU Bilinear Scaler Shader --------------------

static const char* kScaleVS = R"(
struct VSOut { float4 pos : SV_Position; float2 uv : TEXCOORD0; };
VSOut main(uint vid : SV_VertexID) {
    VSOut o;
    float2 p = float2((vid == 1) ? 3.0 : -1.0, (vid == 2) ? -3.0 : 1.0);
    o.pos = float4(p, 0.0, 1.0);
    o.uv  = float2((p.x + 1.0) * 0.5, (1.0 - p.y) * 0.5);
    return o;
}
)";

static const char* kScalePS = R"(
Texture2D srcTex : register(t0);
SamplerState linSamp : register(s0);
float4 main(float4 pos : SV_Position, float2 uv : TEXCOORD0) : SV_Target {
    return srcTex.Sample(linSamp, uv);
}
)";

struct GpuScaler {
    ComPtr<ID3D11VertexShader> vs;
    ComPtr<ID3D11PixelShader> ps;
    ComPtr<ID3D11SamplerState> samp;
    bool ready = false;

    bool init(ID3D11Device* dev) {
        ComPtr<ID3DBlob> vsBlob, psBlob, err;
        if (FAILED(D3DCompile(kScaleVS, std::strlen(kScaleVS), nullptr, nullptr, nullptr,
                              "main", "vs_5_0", 0, 0, &vsBlob, &err))) return false;
        if (FAILED(D3DCompile(kScalePS, std::strlen(kScalePS), nullptr, nullptr, nullptr,
                              "main", "ps_5_0", 0, 0, &psBlob, &err))) return false;
        if (FAILED(dev->CreateVertexShader(vsBlob->GetBufferPointer(), vsBlob->GetBufferSize(), nullptr, &vs))) return false;
        if (FAILED(dev->CreatePixelShader(psBlob->GetBufferPointer(), psBlob->GetBufferSize(), nullptr, &ps))) return false;
        D3D11_SAMPLER_DESC sd{};
        sd.Filter = D3D11_FILTER_MIN_MAG_MIP_LINEAR;
        sd.AddressU = sd.AddressV = sd.AddressW = D3D11_TEXTURE_ADDRESS_CLAMP;
        if (FAILED(dev->CreateSamplerState(&sd, &samp))) return false;
        ready = true;
        return true;
    }

    bool blit(ID3D11Device* dev, ID3D11DeviceContext* ctx,
              ID3D11Texture2D* src, ID3D11Texture2D* dst, int dstW, int dstH) {
        if (!ready || !src || !dst) return false;
        ComPtr<ID3D11ShaderResourceView> srv;
        ComPtr<ID3D11RenderTargetView> rtv;
        if (FAILED(dev->CreateShaderResourceView(src, nullptr, &srv))) return false;
        if (FAILED(dev->CreateRenderTargetView(dst, nullptr, &rtv))) return false;
        D3D11_VIEWPORT vp{};
        vp.Width = (float)dstW;
        vp.Height = (float)dstH;
        vp.MaxDepth = 1.0f;
        ctx->RSSetViewports(1, &vp);
        ID3D11RenderTargetView* rtvs[1] = { rtv.Get() };
        ctx->OMSetRenderTargets(1, rtvs, nullptr);
        ctx->IASetInputLayout(nullptr);
        ctx->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
        ctx->VSSetShader(vs.Get(), nullptr, 0);
        ctx->PSSetShader(ps.Get(), nullptr, 0);
        ID3D11ShaderResourceView* srvs[1] = { srv.Get() };
        ID3D11SamplerState* samps[1] = { samp.Get() };
        ctx->PSSetShaderResources(0, 1, srvs);
        ctx->PSSetSamplers(0, 1, samps);
        ctx->Draw(3, 0);
        ID3D11ShaderResourceView* nullSrv[1] = { nullptr };
        ctx->PSSetShaderResources(0, 1, nullSrv);
        ID3D11RenderTargetView* nullRtv[1] = { nullptr };
        ctx->OMSetRenderTargets(1, nullRtv, nullptr);
        return true;
    }
};

// -------------------- Native NVENC Wrapper (Dynamic nvEncodeAPI64.dll) --------------------

typedef NVENCSTATUS (NVENCAPI* PFN_NvEncodeAPICreateInstance)(NV_ENCODE_API_FUNCTION_LIST*);
typedef NVENCSTATUS (NVENCAPI* PFN_NvEncodeAPIGetMaxSupportedVersion)(uint32_t*);

struct NvencSession {
    HMODULE dll = nullptr;
    NV_ENCODE_API_FUNCTION_LIST fn{};
    void* encoder = nullptr;
    GUID codecGuid{};
    GUID presetGuid{};
    NV_ENC_INITIALIZE_PARAMS initParams{};
    NV_ENC_CONFIG encConfig{};
    NV_ENC_OUTPUT_PTR bitstreamBuf = nullptr;
    bool isHevc = false;
    int width = 1920;
    int height = 1080;
    int fps = 60;
    int bitrateKbps = 12000;

    static constexpr int kRingSize = 4;
    ComPtr<ID3D11Texture2D> ringTex[kRingSize];
    NV_ENC_REGISTERED_PTR ringReg[kRingSize]{};

    bool init(ID3D11Device* dev, int w, int h, int targetFps, int kbps, bool hevc, int gop, bool isLan) {
        width = w;
        height = h;
        fps = targetFps;
        bitrateKbps = kbps;
        isHevc = hevc;

        dll = LoadLibraryW(L"nvEncodeAPI64.dll");
        if (!dll) {
            emit_error("nvEncodeAPI64.dll not found");
            return false;
        }
        auto createFn = reinterpret_cast<PFN_NvEncodeAPICreateInstance>(
            GetProcAddress(dll, "NvEncodeAPICreateInstance"));
        if (!createFn) {
            emit_error("NvEncodeAPICreateInstance symbol missing");
            return false;
        }
        std::memset(&fn, 0, sizeof(fn));
        fn.version = NV_ENCODE_API_FUNCTION_LIST_VER;
        NVENCSTATUS st = createFn(&fn);
        if (st != NV_ENC_SUCCESS) {
            emit_error("NvEncodeAPICreateInstance failed status=" + std::to_string((int)st));
            return false;
        }

        NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS openParams{};
        openParams.version = NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER;
        openParams.deviceType = NV_ENC_DEVICE_TYPE_DIRECTX;
        openParams.device = dev;
        openParams.apiVersion = NVENCAPI_VERSION;
        st = fn.nvEncOpenEncodeSessionEx(&openParams, &encoder);
        if (st != NV_ENC_SUCCESS) {
            emit_error("nvEncOpenEncodeSessionEx failed status=" + std::to_string((int)st));
            return false;
        }

        codecGuid = isHevc ? NV_ENC_CODEC_HEVC_GUID : NV_ENC_CODEC_H264_GUID;
        presetGuid = NV_ENC_PRESET_P2_GUID; // Crisp foliage + <6ms encode on RTX 3050!

        NV_ENC_PRESET_CONFIG presetCfg{};
        presetCfg.version = NV_ENC_PRESET_CONFIG_VER;
        presetCfg.presetCfg.version = NV_ENC_CONFIG_VER;
        st = fn.nvEncGetEncodePresetConfigEx(
            encoder, codecGuid, presetGuid, NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY, &presetCfg);
        if (st != NV_ENC_SUCCESS) {
            emit_error("nvEncGetEncodePresetConfigEx failed status=" + std::to_string((int)st));
            return false;
        }

        encConfig = presetCfg.presetCfg;
        encConfig.version = NV_ENC_CONFIG_VER;
        encConfig.gopLength = (uint32_t)(gop > 0 ? gop : NVENC_INFINITE_GOPLENGTH);
        encConfig.frameIntervalP = 1; // Zero B-frames!
        encConfig.rcParams.rateControlMode = NV_ENC_PARAMS_RC_CBR;
        encConfig.rcParams.averageBitRate = (uint32_t)kbps * 1000U;
        encConfig.rcParams.maxBitRate = (uint32_t)kbps * 1000U;
        uint32_t singleFrameBits = ((uint32_t)kbps * 1000U) / (uint32_t)(fps > 0 ? fps : 60);
        encConfig.rcParams.vbvBufferSize = singleFrameBits * (isLan ? 2U : 1U);
        encConfig.rcParams.vbvInitialDelay = encConfig.rcParams.vbvBufferSize;
        encConfig.rcParams.zeroReorderDelay = 1;
        encConfig.rcParams.lowDelayKeyFrameScale = 1;

        if (isHevc) {
            encConfig.profileGUID = NV_ENC_HEVC_PROFILE_MAIN_GUID;
            encConfig.encodeCodecConfig.hevcConfig.idrPeriod = encConfig.gopLength;
            encConfig.encodeCodecConfig.hevcConfig.repeatSPSPPS = 1;
            encConfig.encodeCodecConfig.hevcConfig.outputAUD = 1;
            encConfig.encodeCodecConfig.hevcConfig.chromaFormatIDC = 1;
        } else {
            encConfig.profileGUID = NV_ENC_H264_PROFILE_HIGH_GUID;
            encConfig.encodeCodecConfig.h264Config.idrPeriod = encConfig.gopLength;
            encConfig.encodeCodecConfig.h264Config.repeatSPSPPS = 1;
            encConfig.encodeCodecConfig.h264Config.outputAUD = 1;
            encConfig.encodeCodecConfig.h264Config.chromaFormatIDC = 1;
        }

        std::memset(&initParams, 0, sizeof(initParams));
        initParams.version = NV_ENC_INITIALIZE_PARAMS_VER;
        initParams.encodeGUID = codecGuid;
        initParams.presetGUID = presetGuid;
        initParams.tuningInfo = NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY;
        initParams.encodeWidth = (uint32_t)width;
        initParams.encodeHeight = (uint32_t)height;
        initParams.darWidth = (uint32_t)width;
        initParams.darHeight = (uint32_t)height;
        initParams.frameRateNum = (uint32_t)fps;
        initParams.frameRateDen = 1;
        initParams.enablePTD = 1;
        initParams.encodeConfig = &encConfig;
        initParams.maxEncodeWidth = (uint32_t)width;
        initParams.maxEncodeHeight = (uint32_t)height;

        st = fn.nvEncInitializeEncoder(encoder, &initParams);
        if (st != NV_ENC_SUCCESS) {
            emit_error("nvEncInitializeEncoder failed status=" + std::to_string((int)st));
            return false;
        }

        NV_ENC_CREATE_BITSTREAM_BUFFER bsParams{};
        bsParams.version = NV_ENC_CREATE_BITSTREAM_BUFFER_VER;
        st = fn.nvEncCreateBitstreamBuffer(encoder, &bsParams);
        if (st != NV_ENC_SUCCESS) {
            emit_error("nvEncCreateBitstreamBuffer failed status=" + std::to_string((int)st));
            return false;
        }
        bitstreamBuf = bsParams.bitstreamBuffer;

        // Allocate & pre-register bounded 3-surface GPU ring (BGRA -> NV_ENC_BUFFER_FORMAT_ARGB)
        D3D11_TEXTURE2D_DESC td{};
        td.Width = (UINT)width;
        td.Height = (UINT)height;
        td.MipLevels = 1;
        td.ArraySize = 1;
        td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DEFAULT;
        td.BindFlags = D3D11_BIND_RENDER_TARGET | D3D11_BIND_SHADER_RESOURCE;

        for (int i = 0; i < kRingSize; ++i) {
            if (FAILED(dev->CreateTexture2D(&td, nullptr, &ringTex[i]))) {
                emit_error("Failed creating NVENC GPU surface ring");
                return false;
            }
            NV_ENC_REGISTER_RESOURCE reg{};
            reg.version = NV_ENC_REGISTER_RESOURCE_VER;
            reg.resourceType = NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX;
            reg.width = (uint32_t)width;
            reg.height = (uint32_t)height;
            reg.resourceToRegister = ringTex[i].Get();
            reg.bufferFormat = NV_ENC_BUFFER_FORMAT_ARGB;
            reg.bufferUsage = NV_ENC_INPUT_IMAGE;
            st = fn.nvEncRegisterResource(encoder, &reg);
            if (st != NV_ENC_SUCCESS) {
                emit_error("nvEncRegisterResource failed status=" + std::to_string((int)st));
                return false;
            }
            ringReg[i] = reg.registeredResource;
        }
        return true;
    }

    bool reconfigure_bitrate(int newKbps, bool isLan) {
        if (!encoder || newKbps < 300 || newKbps > 60000) return false;
        bitrateKbps = newKbps;
        encConfig.rcParams.averageBitRate = (uint32_t)newKbps * 1000U;
        encConfig.rcParams.maxBitRate = (uint32_t)newKbps * 1000U;
        uint32_t singleFrameBits = ((uint32_t)newKbps * 1000U) / (uint32_t)(fps > 0 ? fps : 60);
        encConfig.rcParams.vbvBufferSize = singleFrameBits * (isLan ? 2U : 1U);
        encConfig.rcParams.vbvInitialDelay = encConfig.rcParams.vbvBufferSize;
        NV_ENC_RECONFIGURE_PARAMS rc{};
        rc.version = NV_ENC_RECONFIGURE_PARAMS_VER;
        rc.reInitEncodeParams = initParams;
        rc.reInitEncodeParams.encodeConfig = &encConfig;
        rc.forceIDR = 0;
        return fn.nvEncReconfigureEncoder(encoder, &rc) == NV_ENC_SUCCESS;
    }

    std::string lastErr;
    NVENCSTATUS lastStatus = NV_ENC_SUCCESS;

    bool encode_slot(int slotIdx, uint64_t ptsUs, bool forceIdr,
                     std::vector<uint8_t>& outBytes, bool& outIsKey) {
        outBytes.clear();
        outIsKey = false;
        lastErr.clear();
        lastStatus = NV_ENC_SUCCESS;
        NV_ENC_MAP_INPUT_RESOURCE mapRes{};
        mapRes.version = NV_ENC_MAP_INPUT_RESOURCE_VER;
        mapRes.registeredResource = ringReg[slotIdx];
        NVENCSTATUS mst = fn.nvEncMapInputResource(encoder, &mapRes);
        if (mst != NV_ENC_SUCCESS) {
            lastStatus = mst;
            lastErr = "nvEncMapInputResource failed (status=" + std::to_string((int)mst) + ")";
            return false;
        }

        NV_ENC_PIC_PARAMS pic{};
        pic.version = NV_ENC_PIC_PARAMS_VER;
        pic.inputWidth = (uint32_t)width;
        pic.inputHeight = (uint32_t)height;
        pic.inputPitch = (uint32_t)width;
        pic.inputBuffer = mapRes.mappedResource;
        pic.outputBitstream = bitstreamBuf;
        pic.bufferFmt = mapRes.mappedBufferFmt;
        pic.pictureStruct = NV_ENC_PIC_STRUCT_FRAME;
        pic.inputTimeStamp = ptsUs;
        if (forceIdr) {
            pic.encodePicFlags = NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_OUTPUT_SPSPPS;
        }
        NVENCSTATUS st = fn.nvEncEncodePicture(encoder, &pic);
        if (st == NV_ENC_SUCCESS) {
            NV_ENC_LOCK_BITSTREAM lockBs{};
            lockBs.version = NV_ENC_LOCK_BITSTREAM_VER;
            lockBs.outputBitstream = bitstreamBuf;
            NVENCSTATUS lst = fn.nvEncLockBitstream(encoder, &lockBs);
            if (lst == NV_ENC_SUCCESS) {
                outIsKey = (lockBs.pictureType == NV_ENC_PIC_TYPE_IDR || lockBs.pictureType == NV_ENC_PIC_TYPE_I);
                if (lockBs.bitstreamSizeInBytes > 0 && lockBs.bitstreamBufferPtr) {
                    const uint8_t* ptr = reinterpret_cast<const uint8_t*>(lockBs.bitstreamBufferPtr);
                    outBytes.assign(ptr, ptr + lockBs.bitstreamSizeInBytes);
                } else {
                    lastErr = "nvEncLockBitstream returned 0 bytes";
                }
                fn.nvEncUnlockBitstream(encoder, bitstreamBuf);
            } else {
                lastStatus = lst;
                lastErr = "nvEncLockBitstream failed (status=" + std::to_string((int)lst) + ")";
            }
        } else {
            lastStatus = st;
            lastErr = "nvEncEncodePicture failed (status=" + std::to_string((int)st) + ")";
        }
        fn.nvEncUnmapInputResource(encoder, mapRes.mappedResource);
        return st == NV_ENC_SUCCESS && !outBytes.empty();
    }

    void close() {
        if (encoder) {
            for (int i = 0; i < kRingSize; ++i) {
                if (ringReg[i]) {
                    fn.nvEncUnregisterResource(encoder, ringReg[i]);
                    ringReg[i] = nullptr;
                }
                ringTex[i].Reset();
            }
            if (bitstreamBuf) {
                fn.nvEncDestroyBitstreamBuffer(encoder, bitstreamBuf);
                bitstreamBuf = nullptr;
            }
            fn.nvEncDestroyEncoder(encoder);
            encoder = nullptr;
        }
        if (dll) {
            FreeLibrary(dll);
            dll = nullptr;
        }
    }
};

// -------------------- DXGI Capture (Same-Adapter Zero-Copy OR Cross-Adapter Staging) --------------------

struct CapturePipeline {
    ComPtr<ID3D11Device> capDev;
    ComPtr<ID3D11DeviceContext> capCtx;
    ComPtr<IDXGIOutputDuplication> dupl;
    ComPtr<ID3D11Texture2D> lastCapTex;      // On capDev (last valid frame for static repeats)
    ComPtr<ID3D11Texture2D> stagingRead;     // Only used when cross-adapter (Intel -> RTX)
    ComPtr<ID3D11Texture2D> rtxUploadTex;    // Only used when cross-adapter (on rtxDev)
    bool sameAdapter = false;
    bool hasValidFrame = false;
    int srcW = 0;
    int srcH = 0;
    std::string capAdapterName;
    std::wstring targetDeviceName;

    bool attach(ID3D11Device* rtxDev, ID3D11DeviceContext* rtxCtx,
                const LUID& rtxLuid, const std::wstring& devName) {
        targetDeviceName = devName;
        dupl.Reset();
        lastCapTex.Reset();
        stagingRead.Reset();
        rtxUploadTex.Reset();
        hasValidFrame = false;

        ComPtr<IDXGIFactory1> fac;
        if (FAILED(CreateDXGIFactory1(IID_PPV_ARGS(&fac)))) return false;

        ComPtr<IDXGIAdapter1> foundAdapter;
        ComPtr<IDXGIOutput> foundOutput;
        DXGI_ADAPTER_DESC1 foundDesc{};

        for (UINT ai = 0; ; ++ai) {
            ComPtr<IDXGIAdapter1> ad;
            if (fac->EnumAdapters1(ai, &ad) == DXGI_ERROR_NOT_FOUND) break;
            DXGI_ADAPTER_DESC1 desc{};
            ad->GetDesc1(&desc);
            for (UINT oi = 0; ; ++oi) {
                ComPtr<IDXGIOutput> out;
                if (ad->EnumOutputs(oi, &out) == DXGI_ERROR_NOT_FOUND) break;
                DXGI_OUTPUT_DESC od{};
                out->GetDesc(&od);
                if (devName.empty() || _wcsicmp(od.DeviceName, devName.c_str()) == 0) {
                    foundAdapter = ad;
                    foundOutput = out;
                    foundDesc = desc;
                    break;
                }
            }
            if (foundOutput) break;
        }
        if (!foundOutput) return false;

        capAdapterName = wide_to_utf8(foundDesc.Description);
        sameAdapter = (foundDesc.AdapterLuid.LowPart == rtxLuid.LowPart &&
                       foundDesc.AdapterLuid.HighPart == rtxLuid.HighPart);

        if (sameAdapter) {
            capDev = rtxDev;
            capCtx = rtxCtx;
        } else {
            D3D_FEATURE_LEVEL fl = D3D_FEATURE_LEVEL_11_0;
            UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
            if (FAILED(D3D11CreateDevice(foundAdapter.Get(), D3D_DRIVER_TYPE_UNKNOWN, nullptr,
                                         flags, &fl, 1, D3D11_SDK_VERSION, &capDev, nullptr, &capCtx))) {
                return false;
            }
        }

        ComPtr<IDXGIOutput1> out1;
        if (FAILED(foundOutput.As(&out1))) return false;
        HRESULT hr = out1->DuplicateOutput(capDev.Get(), &dupl);
        if (FAILED(hr)) {
            return false;
        }
        DXGI_OUTDUPL_DESC dd{};
        dupl->GetDesc(&dd);
        srcW = (int)dd.ModeDesc.Width;
        srcH = (int)dd.ModeDesc.Height;

        D3D11_TEXTURE2D_DESC td{};
        td.Width = (UINT)srcW;
        td.Height = (UINT)srcH;
        td.MipLevels = 1;
        td.ArraySize = 1;
        td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DEFAULT;
        td.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        if (FAILED(capDev->CreateTexture2D(&td, nullptr, &lastCapTex))) return false;

        if (!sameAdapter) {
            D3D11_TEXTURE2D_DESC st{};
            st = td;
            st.Usage = D3D11_USAGE_STAGING;
            st.BindFlags = 0;
            st.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
            if (FAILED(capDev->CreateTexture2D(&st, nullptr, &stagingRead))) return false;

            D3D11_TEXTURE2D_DESC up{};
            up = td;
            up.Usage = D3D11_USAGE_DYNAMIC;
            up.BindFlags = D3D11_BIND_SHADER_RESOURCE;
            up.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
            if (FAILED(rtxDev->CreateTexture2D(&up, nullptr, &rtxUploadTex))) return false;
        }
        return true;
    }

    // Grab latest desktop texture onto rtxDev target slot (returns: 1=fresh, 0=repeat, -1=need_reattach)
    int grab_to_rtx(ID3D11Device* rtxDev, ID3D11DeviceContext* rtxCtx, GpuScaler& scaler,
                    ID3D11Texture2D* nvencDst, int dstW, int dstH, UINT timeoutMs) {
        if (!dupl) return -1;
        ComPtr<IDXGIResource> res;
        DXGI_OUTDUPL_FRAME_INFO fi{};
        HRESULT hr = dupl->AcquireNextFrame(timeoutMs, &fi, &res);
        bool fresh = false;
        if (hr == S_OK) {
            ComPtr<ID3D11Texture2D> frameTex;
            if (SUCCEEDED(res.As(&frameTex))) {
                capCtx->CopyResource(lastCapTex.Get(), frameTex.Get());
                hasValidFrame = true;
                fresh = (fi.LastPresentTime.QuadPart != 0 || fi.AccumulatedFrames > 0);
            }
            dupl->ReleaseFrame();
        } else if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
            if (!hasValidFrame) return 0;
            fresh = false;
        } else {
            // Access lost / mode change -> signal reattach
            dupl.Reset();
            return -1;
        }

        if (!hasValidFrame) return 0;

        if (sameAdapter) {
            // 100% ZERO-COPY GPU PATH!
            if (srcW == dstW && srcH == dstH) {
                rtxCtx->CopyResource(nvencDst, lastCapTex.Get());
            } else {
                scaler.blit(rtxDev, rtxCtx, lastCapTex.Get(), nvencDst, dstW, dstH);
            }
        } else {
            // Cross-adapter Optimus path: only copy pixels when a fresh frame arrived!
            if (fresh) {
                capCtx->CopyResource(stagingRead.Get(), lastCapTex.Get());
                D3D11_MAPPED_SUBRESOURCE srcMap{}, dstMap{};
                if (SUCCEEDED(capCtx->Map(stagingRead.Get(), 0, D3D11_MAP_READ, 0, &srcMap))) {
                    if (SUCCEEDED(rtxCtx->Map(rtxUploadTex.Get(), 0, D3D11_MAP_WRITE_DISCARD, 0, &dstMap))) {
                        const uint8_t* sp = reinterpret_cast<const uint8_t*>(srcMap.pData);
                        uint8_t* dp = reinterpret_cast<uint8_t*>(dstMap.pData);
                        const size_t rowBytes = (size_t)srcW * 4;
                        if (srcMap.RowPitch == dstMap.RowPitch) {
                            std::memcpy(dp, sp, (size_t)srcMap.RowPitch * (size_t)srcH);
                        } else {
                            for (int y = 0; y < srcH; ++y) {
                                std::memcpy(dp + (size_t)y * dstMap.RowPitch,
                                            sp + (size_t)y * srcMap.RowPitch, rowBytes);
                            }
                        }
                        rtxCtx->Unmap(rtxUploadTex.Get(), 0);
                    }
                    capCtx->Unmap(stagingRead.Get(), 0);
                }
            }
            if (srcW == dstW && srcH == dstH) {
                rtxCtx->CopyResource(nvencDst, rtxUploadTex.Get());
            } else {
                scaler.blit(rtxDev, rtxCtx, rtxUploadTex.Get(), nvencDst, dstW, dstH);
            }
        }
        return fresh ? 1 : 0;
    }
};

// -------------------- Native C++ WGC Window Capture (CreateForWindow -> RTX Zero-Copy GPU) --------------------

struct WgcWindowCapture {
    HMODULE combase = nullptr;
    HMODULE d3d11mod = nullptr;
    bool roInited = false;
    IUnknown* winrtDev = nullptr;
    IUnknown* item = nullptr;
    IUnknown* pool = nullptr;
    IUnknown* session = nullptr;
    ComPtr<ID3D11Texture2D> lastCapTex;
    bool hasValidFrame = false;
    int srcW = 0;
    int srcH = 0;
    HWND targetHwnd = nullptr;

    static HRESULT vcall_0(void* obj, int idx) {
        using Fn = HRESULT (STDMETHODCALLTYPE*)(void*);
        return ((*reinterpret_cast<void***>(obj))[idx] ? reinterpret_cast<Fn>((*reinterpret_cast<void***>(obj))[idx])(obj) : E_FAIL);
    }

    bool attach(ID3D11Device* rtxDev, HWND hwnd) {
        close();
        if (!hwnd || !IsWindow(hwnd)) return false;
        targetHwnd = hwnd;

        combase = LoadLibraryW(L"combase.dll");
        d3d11mod = LoadLibraryW(L"d3d11.dll");
        if (!combase || !d3d11mod) return false;

        using PFN_RoInit = HRESULT (WINAPI*)(int);
        using PFN_WinCreateStr = HRESULT (WINAPI*)(LPCWSTR, UINT32, void**);
        using PFN_WinDelStr = HRESULT (WINAPI*)(void*);
        using PFN_RoGetFac = HRESULT (WINAPI*)(void*, REFIID, void**);
        using PFN_CreateD3D = HRESULT (WINAPI*)(IDXGIDevice*, IUnknown**);

        auto pRoInit = reinterpret_cast<PFN_RoInit>(GetProcAddress(combase, "RoInitialize"));
        auto pCreateStr = reinterpret_cast<PFN_WinCreateStr>(GetProcAddress(combase, "WindowsCreateString"));
        auto pDelStr = reinterpret_cast<PFN_WinDelStr>(GetProcAddress(combase, "WindowsDeleteString"));
        auto pGetFac = reinterpret_cast<PFN_RoGetFac>(GetProcAddress(combase, "RoGetActivationFactory"));
        auto pCreateD3D = reinterpret_cast<PFN_CreateD3D>(GetProcAddress(d3d11mod, "CreateDirect3D11DeviceFromDXGIDevice"));
        if (!pRoInit || !pCreateStr || !pDelStr || !pGetFac || !pCreateD3D) return false;

        HRESULT hr = pRoInit(1); // RO_INIT_MULTITHREADED
        if (SUCCEEDED(hr)) roInited = true;

        ComPtr<IDXGIDevice> dxgiDev;
        if (FAILED(rtxDev->QueryInterface(IID_PPV_ARGS(&dxgiDev)))) return false;
        if (FAILED(pCreateD3D(dxgiDev.Get(), &winrtDev)) || !winrtDev) return false;

        // IGraphicsCaptureItemInterop {3628E81B-3CAC-4C60-B7F4-23CE0E0C3356}
        static const GUID IID_ItemInterop = {0x3628E81B, 0x3CAC, 0x4C60, {0xB7,0xF4,0x23,0xCE,0x0E,0x0C,0x33,0x56}};
        static const GUID IID_CaptureItem = {0x79C3F95B, 0x31F7, 0x4EC2, {0xA4,0x64,0x63,0x2E,0xF5,0xD3,0x07,0x60}};
        static const GUID IID_PoolStatics2 = {0x589B103F, 0x6BBC, 0x5DF5, {0xA9,0x91,0x02,0xE2,0x8B,0x3B,0x66,0xD5}};

        void* hstrItem = nullptr;
        const wchar_t* clsItem = L"Windows.Graphics.Capture.GraphicsCaptureItem";
        pCreateStr(clsItem, (UINT32)wcslen(clsItem), &hstrItem);
        IUnknown* interop = nullptr;
        hr = pGetFac(hstrItem, IID_ItemInterop, reinterpret_cast<void**>(&interop));
        pDelStr(hstrItem);
        if (FAILED(hr) || !interop) return false;

        using PFN_CreateForWindow = HRESULT (STDMETHODCALLTYPE*)(void*, HWND, REFIID, void**);
        auto fnForWin = reinterpret_cast<PFN_CreateForWindow>((*reinterpret_cast<void***>(interop))[3]);
        hr = fnForWin(interop, hwnd, IID_CaptureItem, reinterpret_cast<void**>(&item));
        interop->Release();
        if (FAILED(hr) || !item) return false;

        struct SizeInt32 { int32_t w; int32_t h; } sz{};
        using PFN_GetSize = HRESULT (STDMETHODCALLTYPE*)(void*, SizeInt32*);
        auto fnSize = reinterpret_cast<PFN_GetSize>((*reinterpret_cast<void***>(item))[7]);
        if (FAILED(fnSize(item, &sz)) || sz.w <= 0 || sz.h <= 0) return false;
        srcW = sz.w;
        srcH = sz.h;

        void* hstrPool = nullptr;
        const wchar_t* clsPool = L"Windows.Graphics.Capture.Direct3D11CaptureFramePool";
        pCreateStr(clsPool, (UINT32)wcslen(clsPool), &hstrPool);
        IUnknown* poolFac = nullptr;
        hr = pGetFac(hstrPool, IID_PoolStatics2, reinterpret_cast<void**>(&poolFac));
        pDelStr(hstrPool);
        if (FAILED(hr) || !poolFac) return false;

        using PFN_CreateFree = HRESULT (STDMETHODCALLTYPE*)(void*, IUnknown*, int32_t, int32_t, uint64_t, IUnknown**);
        auto fnCreateFree = reinterpret_cast<PFN_CreateFree>((*reinterpret_cast<void***>(poolFac))[6]);
        // DirectXPixelFormat::B8G8R8A8UIntNormalized = 87, numberOfBuffers = 2
        uint64_t packedSize = ((uint64_t)(uint32_t)sz.h << 32) | (uint64_t)(uint32_t)sz.w;
        hr = fnCreateFree(poolFac, winrtDev, 87, 2, packedSize, &pool);
        poolFac->Release();
        if (FAILED(hr) || !pool) return false;

        using PFN_CreateSession = HRESULT (STDMETHODCALLTYPE*)(void*, IUnknown*, IUnknown**);
        auto fnSess = reinterpret_cast<PFN_CreateSession>((*reinterpret_cast<void***>(pool))[10]);
        hr = fnSess(pool, item, &session);
        if (FAILED(hr) || !session) return false;

        // StartCapture() is vtable slot 6 on IGraphicsCaptureSession
        hr = vcall_0(session, 6);
        if (FAILED(hr)) return false;

        D3D11_TEXTURE2D_DESC td{};
        td.Width = (UINT)srcW;
        td.Height = (UINT)srcH;
        td.MipLevels = 1;
        td.ArraySize = 1;
        td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DEFAULT;
        td.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        if (FAILED(rtxDev->CreateTexture2D(&td, nullptr, &lastCapTex))) return false;
        return true;
    }

    int grab_to_rtx(ID3D11Device* rtxDev, ID3D11DeviceContext* rtxCtx, GpuScaler& scaler,
                    ID3D11Texture2D* nvencDst, int dstW, int dstH) {
        if (!pool || !IsWindow(targetHwnd)) return -1;
        static const GUID IID_DxgiAccess = {0xA9B3D012, 0x3DF2, 0x4EE3, {0xB8,0xD1,0x86,0x95,0xF4,0x57,0xD3,0xC1}};
        using PFN_TryNext = HRESULT (STDMETHODCALLTYPE*)(void*, IUnknown**);
        auto fnTry = reinterpret_cast<PFN_TryNext>((*reinterpret_cast<void***>(pool))[7]);
        IUnknown* frame = nullptr;
        HRESULT hr = fnTry(pool, &frame);
        if (FAILED(hr)) return -1;
        bool fresh = false;
        if (frame) {
            using PFN_GetSurf = HRESULT (STDMETHODCALLTYPE*)(void*, IUnknown**);
            auto fnSurf = reinterpret_cast<PFN_GetSurf>((*reinterpret_cast<void***>(frame))[6]);
            IUnknown* surf = nullptr;
            if (SUCCEEDED(fnSurf(frame, &surf)) && surf) {
                IUnknown* acc = nullptr;
                if (SUCCEEDED(surf->QueryInterface(IID_DxgiAccess, reinterpret_cast<void**>(&acc))) && acc) {
                    using PFN_GetIface = HRESULT (STDMETHODCALLTYPE*)(void*, REFIID, void**);
                    auto fnIface = reinterpret_cast<PFN_GetIface>((*reinterpret_cast<void***>(acc))[3]);
                    ID3D11Texture2D* tex = nullptr;
                    if (SUCCEEDED(fnIface(acc, __uuidof(ID3D11Texture2D), reinterpret_cast<void**>(&tex))) && tex) {
                        D3D11_TEXTURE2D_DESC td{};
                        tex->GetDesc(&td);
                        if ((int)td.Width != srcW || (int)td.Height != srcH) {
                            srcW = (int)td.Width;
                            srcH = (int)td.Height;
                            D3D11_TEXTURE2D_DESC ntd{};
                            ntd.Width = td.Width; ntd.Height = td.Height;
                            ntd.MipLevels = 1; ntd.ArraySize = 1;
                            ntd.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
                            ntd.SampleDesc.Count = 1;
                            ntd.Usage = D3D11_USAGE_DEFAULT;
                            ntd.BindFlags = D3D11_BIND_SHADER_RESOURCE;
                            lastCapTex.Reset();
                            rtxDev->CreateTexture2D(&ntd, nullptr, &lastCapTex);
                        }
                        if (lastCapTex) {
                            rtxCtx->CopyResource(lastCapTex.Get(), tex);
                            hasValidFrame = true;
                            fresh = true;
                        }
                        tex->Release();
                    }
                    acc->Release();
                }
                surf->Release();
            }
            frame->Release();
        }
        if (!hasValidFrame || !lastCapTex) return 0;
        if (srcW == dstW && srcH == dstH) {
            rtxCtx->CopyResource(nvencDst, lastCapTex.Get());
        } else {
            scaler.blit(rtxDev, rtxCtx, lastCapTex.Get(), nvencDst, dstW, dstH);
        }
        return fresh ? 1 : 0;
    }

    void close() {
        lastCapTex.Reset();
        if (session) { session->Release(); session = nullptr; }
        if (pool) { pool->Release(); pool = nullptr; }
        if (item) { item->Release(); item = nullptr; }
        if (winrtDev) { winrtDev->Release(); winrtDev = nullptr; }
        hasValidFrame = false;
    }
};

// -------------------- Main --------------------

static std::atomic<bool> g_stop{false};
static std::atomic<bool> g_force_idr{false};
static std::atomic<int64_t> g_idr_req_us{0};
static std::atomic<int> g_pending_bitrate{0};
static std::condition_variable* g_raw_cv_ptr = nullptr;
static std::condition_variable* g_out_cv_ptr = nullptr;

static void notify_pipeline_wake() {
    if (g_raw_cv_ptr) g_raw_cv_ptr->notify_all();
    if (g_out_cv_ptr) g_out_cv_ptr->notify_all();
}

static void stdin_control_thread() {
    std::string line;
    while (!g_stop.load() && std::getline(std::cin, line)) {
        if (line.find("\"stop\"") != std::string::npos) {
            g_stop.store(true);
            notify_pipeline_wake();
            break;
        }
        if (line.find("\"idr\"") != std::string::npos) {
            g_idr_req_us.store(now_us());
            g_force_idr.store(true);
            notify_pipeline_wake();
        }
        auto pos = line.find("\"kbps\"");
        if (pos != std::string::npos) {
            auto colon = line.find(':', pos);
            if (colon != std::string::npos) {
                int val = std::atoi(line.c_str() + colon + 1);
                if (val >= 300 && val <= 60000) {
                    g_pending_bitrate.store(val);
                    notify_pipeline_wake();
                }
            }
        }
    }
    // EOF on stdin (parent closed pipe) -> clean exit!
    g_stop.store(true);
    notify_pipeline_wake();
}

int main(int argc, char** argv) {
    if (auto u32 = GetModuleHandleW(L"user32.dll")) {
        using PFN_SetDpi = BOOL (WINAPI*)(HANDLE);
        if (auto fnDpi = reinterpret_cast<PFN_SetDpi>(GetProcAddress(u32, "SetProcessDpiAwarenessContext"))) {
            fnDpi(reinterpret_cast<HANDLE>(static_cast<intptr_t>(-4)));
        }
    }
    timeBeginPeriod(1);
    _setmode(_fileno(stdout), _O_BINARY);

    int monitorIdx = 0;
    std::wstring explicitDevice;
    HWND targetHwnd = nullptr;
    int width = 1920;
    int height = 1080;
    int fps = 60;
    int bitrateKbps = 12000;
    int gop = 60;
    bool isHevc = true;
    bool isLan = true;

    for (int i = 1; i + 1 < argc; i += 2) {
        std::string k = argv[i];
        std::string v = argv[i + 1];
        if (k == "--monitor") monitorIdx = std::atoi(v.c_str());
        else if (k == "--hwnd") targetHwnd = reinterpret_cast<HWND>(static_cast<uintptr_t>(std::strtoull(v.c_str(), nullptr, 0)));
        else if (k == "--device") {
            int wlen = MultiByteToWideChar(CP_UTF8, 0, v.c_str(), -1, nullptr, 0);
            if (wlen > 1) {
                explicitDevice.assign(wlen - 1, L'\0');
                MultiByteToWideChar(CP_UTF8, 0, v.c_str(), -1, &explicitDevice[0], wlen);
            }
        }
        else if (k == "--width") width = std::atoi(v.c_str());
        else if (k == "--height") height = std::atoi(v.c_str());
        else if (k == "--fps") fps = std::atoi(v.c_str());
        else if (k == "--bitrate") bitrateKbps = std::atoi(v.c_str());
        else if (k == "--gop") gop = std::atoi(v.c_str());
        else if (k == "--codec") isHevc = (v == "hevc" || v == "h265");
        else if (k == "--lan") isLan = (v == "1" || v == "true");
    }

    // 1. Find NVIDIA GPU adapter for NVENC
    ComPtr<IDXGIFactory1> fac;
    if (FAILED(CreateDXGIFactory1(IID_PPV_ARGS(&fac)))) {
        emit_error("CreateDXGIFactory1 failed");
        timeEndPeriod(1);
        return 2;
    }
    ComPtr<IDXGIAdapter1> nvAdapter;
    DXGI_ADAPTER_DESC1 nvDesc{};
    for (UINT i = 0; ; ++i) {
        ComPtr<IDXGIAdapter1> ad;
        if (fac->EnumAdapters1(i, &ad) == DXGI_ERROR_NOT_FOUND) break;
        DXGI_ADAPTER_DESC1 d{};
        ad->GetDesc1(&d);
        if (d.VendorId == 0x10DE) { // NVIDIA
            nvAdapter = ad;
            nvDesc = d;
            break;
        }
    }
    if (!nvAdapter) {
        emit_error("No NVIDIA GPU adapter found for native NVENC");
        timeEndPeriod(1);
        return 3;
    }

    ComPtr<ID3D11Device> rtxDev;
    ComPtr<ID3D11DeviceContext> rtxCtx;
    D3D_FEATURE_LEVEL fl = D3D_FEATURE_LEVEL_11_0;
    if (FAILED(D3D11CreateDevice(nvAdapter.Get(), D3D_DRIVER_TYPE_UNKNOWN, nullptr,
                                 D3D11_CREATE_DEVICE_BGRA_SUPPORT, &fl, 1,
                                 D3D11_SDK_VERSION, &rtxDev, nullptr, &rtxCtx))) {
        emit_error("D3D11CreateDevice on NVIDIA adapter failed");
        timeEndPeriod(1);
        return 4;
    }

    // Enable D3D11 multithread protection so Capture Thread (rtxCtx) and Async NVENC Thread safely share rtxDev.
    ComPtr<ID3D10Multithread> d3dMt;
    if (SUCCEEDED(rtxDev.As(&d3dMt)) && d3dMt) {
        d3dMt->SetMultithreadProtected(TRUE);
    }

    GpuScaler scaler;
    scaler.init(rtxDev.Get());

    // 2. Attach WGC Window Capture (--hwnd) OR DXGI Display Capture (--device / --monitor)
    bool useWgcWin = (targetHwnd != nullptr);
    WgcWindowCapture wgcCap;
    CapturePipeline cap;
    std::wstring targetDevName = explicitDevice;
    std::string capAdapterLabel;
    bool isZeroCopy = false;
    if (useWgcWin) {
        if (!wgcCap.attach(rtxDev.Get(), targetHwnd)) {
            emit_error("WGC CreateForWindow attach failed for hwnd");
            timeEndPeriod(1);
            return 5;
        }
        capAdapterLabel = wide_to_utf8(nvDesc.Description) + " (WGC Window)";
        isZeroCopy = true;
    } else {
        if (targetDevName.empty()) {
            auto mons = list_win32_monitors();
            if (!mons.empty()) {
                int clamped = (monitorIdx >= 0 && monitorIdx < (int)mons.size()) ? monitorIdx : 0;
                targetDevName = mons[clamped].deviceName;
            }
        }
        if (!cap.attach(rtxDev.Get(), rtxCtx.Get(), nvDesc.AdapterLuid, targetDevName)) {
            emit_error("DXGI DuplicateOutput attach failed on monitor " + std::to_string(monitorIdx));
            timeEndPeriod(1);
            return 5;
        }
        capAdapterLabel = cap.capAdapterName;
        isZeroCopy = cap.sameAdapter;
    }

    // 3. Initialize native NVENC session directly on rtxDev
    NvencSession enc;
    if (!enc.init(rtxDev.Get(), width, height, fps, bitrateKbps, isHevc, gop, isLan)) {
        wgcCap.close();
        timeEndPeriod(1);
        return 6;
    }

    std::string backendName = isHevc ? "nvenc_d3d11_hevc" : "nvenc_d3d11_h264";
    std::string nvName = wide_to_utf8(nvDesc.Description);
    emit_json(
        std::string("{\"type\":\"ready\",\"backend\":\"") + backendName +
        "\",\"pipeline\":\"async_3stage\",\"codec\":\"" + (isHevc ? "hevc" : "h264") +
        "\",\"adapter\":\"" + json_escape(nvName) +
        "\",\"cap_adapter\":\"" + json_escape(capAdapterLabel) +
        "\",\"capture_kind\":\"" + (useWgcWin ? "wgc_window" : "dxgi_monitor") +
        "\",\"zero_copy\":" + (isZeroCopy ? "true" : "false") +
        ",\"width\":" + std::to_string(width) +
        ",\"height\":" + std::to_string(height) +
        ",\"fps\":" + std::to_string(fps) + "}"
    );

    // =========================================================================
    // FarmBot v7 3-Stage Asynchronous GPU Pipeline:
    //   Stage 1 (capThread):  DXGI/WGC -> Latest-Frame 4-Slot GPU Ring Buffer
    //   Stage 2 (enc loop):   Async NVENC Encode + Live Bitrate Reconfig
    //   Stage 3 (outThread):  Dedicated Bounded Packet Writer (never blocks GPU)
    // =========================================================================
    struct RawFrameMeta {
        bool valid = false;
        bool isFresh = false;
        int64_t capUs = 0;
        uint32_t ptsMs = 0;
    };
    struct EncodedAuPacket {
        std::vector<uint8_t> data;
        uint8_t flags = 0;
        uint32_t ptsMs = 0;
        uint16_t cap10 = 0;
        uint16_t enc10 = 0;
        bool isKey = false;
    };

    std::mutex rawMtx;
    std::condition_variable rawCv;
    int latestSlot = -1;
    int encodingSlot = -1;
    RawFrameMeta slotMeta[NvencSession::kRingSize];

    static constexpr size_t kMaxOutQueue = 4;
    std::mutex outMtx;
    std::condition_variable outCv;
    std::deque<EncodedAuPacket> outQueue;

    std::mutex statMtx;
    int statFresh = 0, statRep = 0, statCapCnt = 0, statRawDropped = 0;
    double statCapSumMs = 0.0, statCapMaxMs = 0.0;
    int statOutDropped = 0;
    std::atomic<bool> curZeroCopy{isZeroCopy};

    g_raw_cv_ptr = &rawCv;
    g_out_cv_ptr = &outCv;

    std::thread ctrlThread(stdin_control_thread);

    const int64_t tStartUs = now_us();
    const int64_t periodUs = 1000000LL / (fps > 0 ? fps : 60);

    // Stage 3: Dedicated Output Writer Thread (isolates stdout/pipe backpressure from NVENC & DXGI!)
    std::thread outThread([&]() {
        while (true) {
            EncodedAuPacket pkt;
            {
                std::unique_lock<std::mutex> lk(outMtx);
                outCv.wait(lk, [&]() { return !outQueue.empty() || g_stop.load(); });
                if (g_stop.load()) break;
                pkt = std::move(outQueue.front());
                outQueue.pop_front();
            }
            if (!write_au_packet(pkt.data.data(), (uint32_t)pkt.data.size(), pkt.flags, pkt.ptsMs, pkt.cap10, pkt.enc10)) {
                g_stop.store(true);
                rawCv.notify_all();
                outCv.notify_all();
                break;
            }
        }
    });

    // Stage 1: Independent DXGI/WGC GPU Capture Thread -> Latest-Frame GPU Ring Buffer
    std::thread capThread([&]() {
        HANDLE paceTimer = CreateWaitableTimerExW(nullptr, nullptr, 0x00000002 /* CREATE_WAITABLE_TIMER_HIGH_RESOLUTION */, TIMER_ALL_ACCESS);
        if (!paceTimer) paceTimer = CreateWaitableTimerW(nullptr, TRUE, nullptr);
        int64_t nextTickUs = now_us();
        uint32_t lastPtsMs = 0;
        int lastCapSlot = 0;
        int reattachFails = 0;
        bool firstCap = true;

        while (!g_stop.load()) {
            int writeSlot = -1;
            {
                std::lock_guard<std::mutex> lk(rawMtx);
                for (int k = 1; k <= NvencSession::kRingSize; ++k) {
                    int cand = (lastCapSlot + k) % NvencSession::kRingSize;
                    if (cand != encodingSlot && cand != latestSlot) {
                        writeSlot = cand;
                        break;
                    }
                }
            }
            if (writeSlot < 0) {
                Sleep(1);
                continue;
            }

            int64_t tc0 = now_us();
            int grabRes = useWgcWin
                ? wgcCap.grab_to_rtx(rtxDev.Get(), rtxCtx.Get(), scaler, enc.ringTex[writeSlot].Get(), width, height)
                : cap.grab_to_rtx(rtxDev.Get(), rtxCtx.Get(), scaler, enc.ringTex[writeSlot].Get(), width, height, firstCap ? 100 : 1);
            int64_t tc1 = now_us();

            if (grabRes < 0) {
                ++reattachFails;
                if (reattachFails > 15) {
                    emit_error(useWgcWin ? "WGC game window closed or lost" : "DXGI capture lost permanently");
                    g_stop.store(true);
                    rawCv.notify_all();
                    outCv.notify_all();
                    break;
                }
                Sleep(50);
                if (!useWgcWin && cap.attach(rtxDev.Get(), rtxCtx.Get(), nvDesc.AdapterLuid, targetDevName)) {
                    reattachFails = 0;
                    curZeroCopy.store(cap.sameAdapter);
                }
                continue;
            }
            reattachFails = 0;
            bool hasValid = useWgcWin ? wgcCap.hasValidFrame : cap.hasValidFrame;
            if (!hasValid) {
                Sleep(2);
                continue;
            }
            firstCap = false;

            // Submit D3D11 copy/scale commands before handing GPU texture slot to Async NVENC thread!
            rtxCtx->Flush();
            lastCapSlot = writeSlot;

            bool isFresh = (grabRes == 1);
            double capMs = (double)(tc1 - tc0) / 1000.0;
            uint32_t ptsMs = (uint32_t)((tc1 - tStartUs) / 1000LL);
            if (ptsMs <= lastPtsMs && lastPtsMs > 0) ptsMs = lastPtsMs + 1;
            lastPtsMs = ptsMs;

            int droppedNow = 0;
            {
                std::lock_guard<std::mutex> lk(rawMtx);
                if (latestSlot != -1) {
                    // Encoder was still busy -> discard obsolete unencoded raw GPU texture cleanly (0 latency buildup!)
                    droppedNow = 1;
                }
                slotMeta[writeSlot].valid = true;
                slotMeta[writeSlot].isFresh = isFresh;
                slotMeta[writeSlot].capUs = tc1 - tc0;
                slotMeta[writeSlot].ptsMs = ptsMs;
                latestSlot = writeSlot;
            }
            {
                std::lock_guard<std::mutex> slk(statMtx);
                if (isFresh) ++statFresh; else ++statRep;
                ++statCapCnt;
                statCapSumMs += capMs;
                if (capMs > statCapMaxMs) statCapMaxMs = capMs;
                statRawDropped += droppedNow;
            }
            rawCv.notify_one();

            nextTickUs += periodUs;
            int64_t remUs = nextTickUs - now_us();
            if (remUs < -periodUs * 2) {
                nextTickUs = now_us();
            } else if (remUs > 500) {
                if (paceTimer) {
                    LARGE_INTEGER due{};
                    due.QuadPart = -remUs * 10LL;
                    if (SetWaitableTimer(paceTimer, &due, 0, nullptr, nullptr, FALSE)) {
                        WaitForSingleObject(paceTimer, 50);
                    } else {
                        Sleep((DWORD)(remUs / 1000));
                    }
                } else {
                    Sleep((DWORD)(remUs / 1000));
                }
            }
        }
        if (paceTimer) CloseHandle(paceTimer);
    });

    // Stage 2: Asynchronous NVENC Encoder Loop (consumes newest GPU surface slot independently)
    int consecEncodeFails = 0;
    bool firstFrame = true;
    int64_t statStartUs = tStartUs;
    int statEnc = 0, statEncFails = 0;
    std::string statLastEncErr;
    double statEncSumMs = 0.0, statEncMaxMs = 0.0, lastIdrMs = 0.0;
    std::vector<uint8_t> auBuf;
    auBuf.reserve(262144);

    while (!g_stop.load()) {
        int reqKbps = g_pending_bitrate.exchange(0);
        if (reqKbps > 0) {
            enc.reconfigure_bitrate(reqKbps, isLan);
        }

        int encSlot = -1;
        RawFrameMeta meta{};
        {
            std::unique_lock<std::mutex> lk(rawMtx);
            rawCv.wait_for(lk, std::chrono::milliseconds(50), [&]() {
                return latestSlot != -1 || g_stop.load() || g_pending_bitrate.load() > 0;
            });
            if (g_stop.load()) break;
            if (latestSlot != -1) {
                encSlot = latestSlot;
                latestSlot = -1;
                encodingSlot = encSlot;
                meta = slotMeta[encSlot];
            }
        }

        if (encSlot >= 0) {
            bool wantIdr = firstFrame || g_force_idr.exchange(false);
            firstFrame = false;

            int64_t te0 = now_us();
            bool outKey = false;
            bool okEnc = enc.encode_slot(encSlot, (uint64_t)meta.ptsMs * 1000ULL, wantIdr, auBuf, outKey);
            int64_t te1 = now_us();

            {
                std::lock_guard<std::mutex> lk(rawMtx);
                encodingSlot = -1;
            }

            if (okEnc) {
                consecEncodeFails = 0;
                ++statEnc;
                double encMs = (double)(te1 - te0) / 1000.0;
                statEncSumMs += encMs;
                if (encMs > statEncMaxMs) statEncMaxMs = encMs;
                if (outKey) {
                    int64_t reqUs = g_idr_req_us.exchange(0);
                    if (reqUs > 0 && te1 > reqUs) {
                        lastIdrMs = (double)(te1 - reqUs) / 1000.0;
                    }
                }
                EncodedAuPacket pkt;
                pkt.data.swap(auBuf);
                auBuf.reserve(262144);
                pkt.flags = (uint8_t)((outKey ? 1 : 0) | (meta.isFresh ? 2 : 0));
                pkt.ptsMs = meta.ptsMs;
                pkt.cap10 = (uint16_t)std::min<int64_t>(65535, meta.capUs / 10);
                pkt.enc10 = (uint16_t)std::min<int64_t>(65535, (te1 - te0) / 10);
                pkt.isKey = outKey;

                int droppedOutNow = 0;
                {
                    std::lock_guard<std::mutex> olk(outMtx);
                    if (outQueue.size() >= kMaxOutQueue) {
                        if (outKey) {
                            droppedOutNow = (int)outQueue.size();
                            outQueue.clear();
                            outQueue.push_back(std::move(pkt));
                        } else {
                            // Output pipe backpressured -> flush stale compressed backlog and trigger clean IDR recovery!
                            droppedOutNow = (int)outQueue.size() + 1;
                            outQueue.clear();
                            g_force_idr.store(true);
                        }
                    } else {
                        outQueue.push_back(std::move(pkt));
                    }
                }
                if (droppedOutNow > 0) {
                    std::lock_guard<std::mutex> slk(statMtx);
                    statOutDropped += droppedOutNow;
                }
                outCv.notify_one();
            } else {
                ++consecEncodeFails;
                ++statEncFails;
                if (!enc.lastErr.empty()) statLastEncErr = enc.lastErr;
                if (consecEncodeFails >= 30) {
                    emit_error(std::string("NVENC encode failed 30 consecutive frames: ") + (statLastEncErr.empty() ? "unknown" : statLastEncErr));
                    g_stop.store(true);
                    break;
                }
            }
        }

        int64_t now = now_us();
        if (now - statStartUs >= 1000000LL) {
            double dt = (double)(now - statStartUs) / 1000000.0;
            int snapFresh = 0, snapRep = 0, snapCapCnt = 0, snapRawDrop = 0, snapOutDrop = 0;
            double snapCapSum = 0.0, snapCapMax = 0.0;
            {
                std::lock_guard<std::mutex> slk(statMtx);
                snapFresh = statFresh; statFresh = 0;
                snapRep = statRep; statRep = 0;
                snapCapCnt = statCapCnt; statCapCnt = 0;
                snapCapSum = statCapSumMs; statCapSumMs = 0.0;
                snapCapMax = statCapMaxMs; statCapMaxMs = 0.0;
                snapRawDrop = statRawDropped; statRawDropped = 0;
                snapOutDrop = statOutDropped; statOutDropped = 0;
            }
            double capAvgMs = snapCapCnt > 0 ? (snapCapSum / (double)snapCapCnt) : 0.0;
            double encAvgMs = statEnc > 0 ? (statEncSumMs / (double)statEnc) : 0.0;
            char buf[768];
            std::snprintf(
                buf, sizeof(buf),
                "{\"type\":\"stats\",\"pipeline\":\"async_3stage\",\"fresh_fps\":%.1f,\"rep_fps\":%.1f,\"enc_fps\":%.1f,"
                "\"cap_ms_avg\":%.2f,\"cap_ms_max\":%.2f,\"enc_ms_avg\":%.2f,\"enc_ms_max\":%.2f,"
                "\"raw_dropped\":%d,\"out_dropped\":%d,\"idr_req_to_out_ms\":%.2f,\"zero_copy\":%s,"
                "\"enc_fails\":%d,\"last_enc_err\":\"%s\"}",
                snapFresh / dt, snapRep / dt, statEnc / dt,
                capAvgMs, snapCapMax, encAvgMs, statEncMaxMs,
                snapRawDrop, snapOutDrop, lastIdrMs,
                curZeroCopy.load() ? "true" : "false",
                statEncFails,
                json_escape(statLastEncErr).c_str()
            );
            emit_json(buf);
            statStartUs = now;
            statEnc = statEncFails = 0;
            statLastEncErr.clear();
            statEncSumMs = statEncMaxMs = 0.0;
        }
    }

    g_stop.store(true);
    rawCv.notify_all();
    outCv.notify_all();
    if (capThread.joinable()) capThread.join();
    if (outThread.joinable()) outThread.join();
    g_raw_cv_ptr = nullptr;
    g_out_cv_ptr = nullptr;
    enc.close();
    wgcCap.close();
    if (ctrlThread.joinable()) ctrlThread.detach();
    timeEndPeriod(1);
    return 0;
}
