// FarmBot 7 Dedicated Native C++ D3D11 Capture + GPU Scale + True Async NVENC + Native UDP/FEC Engine
//
// 4-Stage Fully Asynchronous Native Pipeline (Zero Python in Video Hot Path!):
//   Stage 1 (capThread):  DXGI/WGC -> 5-Slot Latest-Frame GPU Ring Buffer
//   Stage 2a (submit):    Non-blocking NVENC Submit (enableEncodeAsync=1 + Event Pool)
//   Stage 2b (lockThread):Overlapped Win32 Event Wait + NVENC Bitstream Lock
//   Stage 3 (netThread):  Native Winsock2 UDP + 64-bit XOR-FEC + Byte Pacing (or stdout WS fallback)
//
// Build (LLVM-MinGW x86_64):
//   x86_64-w64-mingw32-clang++ -O3 -std=c++17 farmbot7_nvenc.cpp -o ../bin/farmbot7_nvenc.exe ^
//       -Ithird_party -ld3d11 -ldxgi -ld3dcompiler -lwinmm -luser32 -lws2_32 -static-libgcc -static-libstdc++

#define NOMINMAX
#define WIN32_LEAN_AND_MEAN
#define _WIN32_WINNT 0x0A00
#include <winsock2.h>
#include <ws2tcpip.h>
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

static int64_t qpc_to_us(int64_t qpcVal) {
    static LARGE_INTEGER freq = []() {
        LARGE_INTEGER f;
        QueryPerformanceFrequency(&f);
        return f;
    }();
    return (qpcVal * 1000000LL) / freq.QuadPart;
}

static int64_t now_us() {
    LARGE_INTEGER c;
    QueryPerformanceCounter(&c);
    return qpc_to_us(c.QuadPart);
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
    bool isHevc = false;
    bool asyncMode = false;
    int width = 1920;
    int height = 1080;
    int fps = 60;
    int bitrateKbps = 12000;

    static constexpr int kRingSize = 5;
    static constexpr int kAsyncDepth = 3;
    ComPtr<ID3D11Texture2D> ringTex[kRingSize];
    NV_ENC_REGISTERED_PTR ringReg[kRingSize]{};
    NV_ENC_OUTPUT_PTR bitstreamBuf[kAsyncDepth]{};
    HANDLE completionEvents[kAsyncDepth]{};

    bool init(ID3D11Device* dev, int w, int h, int targetFps, int kbps, bool hevc, int gop, bool isLan) {
        width = w;
        height = h;
        fps = targetFps;
        bitrateKbps = kbps;
        isHevc = hevc;
        asyncMode = false;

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
        presetGuid = NV_ENC_PRESET_P1_GUID; // Fastest hardware preset: lowest vGPU/NVENC contention under 100% 3D game load!

        // Query true hardware asynchronous NVENC capability (overlaps submit & bitstream lock via Win32 Events!)
        if (fn.nvEncGetEncodeCaps && fn.nvEncRegisterAsyncEvent && fn.nvEncUnregisterAsyncEvent) {
            NV_ENC_CAPS_PARAM capsParam{};
            capsParam.version = NV_ENC_CAPS_PARAM_VER;
            capsParam.capsToQuery = NV_ENC_CAPS_ASYNC_ENCODE_SUPPORT;
            int asyncCap = 0;
            if (fn.nvEncGetEncodeCaps(encoder, codecGuid, &capsParam, &asyncCap) == NV_ENC_SUCCESS && asyncCap > 0) {
                asyncMode = true;
            }
        }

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
        initParams.enableEncodeAsync = asyncMode ? 1U : 0U;
        initParams.enablePTD = 1;
        initParams.encodeConfig = &encConfig;
        initParams.maxEncodeWidth = (uint32_t)width;
        initParams.maxEncodeHeight = (uint32_t)height;

        st = fn.nvEncInitializeEncoder(encoder, &initParams);
        if (st != NV_ENC_SUCCESS && asyncMode) {
            // Graceful fallback to synchronous NVENC if driver rejects async init
            asyncMode = false;
            initParams.enableEncodeAsync = 0U;
            st = fn.nvEncInitializeEncoder(encoder, &initParams);
        }
        if (st != NV_ENC_SUCCESS) {
            emit_error("nvEncInitializeEncoder failed status=" + std::to_string((int)st));
            return false;
        }

        for (int i = 0; i < kAsyncDepth; ++i) {
            NV_ENC_CREATE_BITSTREAM_BUFFER bsParams{};
            bsParams.version = NV_ENC_CREATE_BITSTREAM_BUFFER_VER;
            st = fn.nvEncCreateBitstreamBuffer(encoder, &bsParams);
            if (st != NV_ENC_SUCCESS) {
                emit_error("nvEncCreateBitstreamBuffer failed status=" + std::to_string((int)st));
                return false;
            }
            bitstreamBuf[i] = bsParams.bitstreamBuffer;
            if (asyncMode) {
                completionEvents[i] = CreateEventW(nullptr, FALSE, FALSE, nullptr);
                if (!completionEvents[i]) {
                    emit_error("CreateEventW failed for NVENC async event");
                    return false;
                }
                NV_ENC_EVENT_PARAMS evP{};
                evP.version = NV_ENC_EVENT_PARAMS_VER;
                evP.completionEvent = completionEvents[i];
                st = fn.nvEncRegisterAsyncEvent(encoder, &evP);
                if (st != NV_ENC_SUCCESS) {
                    emit_error("nvEncRegisterAsyncEvent failed status=" + std::to_string((int)st));
                    return false;
                }
            }
        }

        // Allocate & pre-register bounded 5-surface GPU ring (BGRA -> NV_ENC_BUFFER_FORMAT_ARGB)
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

    // Stage 2a: Non-blocking NVENC hardware submit (returns immediately in asyncMode without locking bitstream!)
    bool submit_slot(int slotIdx, int ticketIdx, uint64_t ptsUs, bool forceIdr,
                     NV_ENC_INPUT_PTR& outMapped, std::string& errOut) {
        outMapped = nullptr;
        errOut.clear();
        NV_ENC_MAP_INPUT_RESOURCE mapRes{};
        mapRes.version = NV_ENC_MAP_INPUT_RESOURCE_VER;
        mapRes.registeredResource = ringReg[slotIdx];
        NVENCSTATUS mst = fn.nvEncMapInputResource(encoder, &mapRes);
        if (mst != NV_ENC_SUCCESS) {
            errOut = "nvEncMapInputResource failed (status=" + std::to_string((int)mst) + ")";
            return false;
        }
        NV_ENC_PIC_PARAMS pic{};
        pic.version = NV_ENC_PIC_PARAMS_VER;
        pic.inputWidth = (uint32_t)width;
        pic.inputHeight = (uint32_t)height;
        pic.inputPitch = (uint32_t)width;
        pic.inputBuffer = mapRes.mappedResource;
        pic.outputBitstream = bitstreamBuf[ticketIdx];
        pic.bufferFmt = mapRes.mappedBufferFmt;
        pic.pictureStruct = NV_ENC_PIC_STRUCT_FRAME;
        pic.inputTimeStamp = ptsUs;
        if (asyncMode && completionEvents[ticketIdx]) {
            ResetEvent(completionEvents[ticketIdx]);
            pic.completionEvent = completionEvents[ticketIdx];
        }
        if (forceIdr) {
            pic.encodePicFlags = NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_OUTPUT_SPSPPS;
        }
        NVENCSTATUS st = fn.nvEncEncodePicture(encoder, &pic);
        if (st != NV_ENC_SUCCESS) {
            fn.nvEncUnmapInputResource(encoder, mapRes.mappedResource);
            errOut = "nvEncEncodePicture failed (status=" + std::to_string((int)st) + ")";
            return false;
        }
        outMapped = mapRes.mappedResource;
        return true;
    }

    // Stage 2b: Overlapped Win32 event wait + NVENC bitstream lock (runs on dedicated lockThread!)
    bool finish_slot(int ticketIdx, NV_ENC_INPUT_PTR mappedRes,
                     std::vector<uint8_t>& outBytes, bool& outIsKey, std::string& errOut) {
        outBytes.clear();
        outIsKey = false;
        errOut.clear();
        bool ok = false;
        if (asyncMode && completionEvents[ticketIdx]) {
            DWORD wr = WaitForSingleObject(completionEvents[ticketIdx], 250);
            if (wr != WAIT_OBJECT_0) {
                errOut = "NVENC async completionEvent timeout";
                fn.nvEncUnmapInputResource(encoder, mappedRes);
                return false;
            }
        }
        NV_ENC_LOCK_BITSTREAM lockBs{};
        lockBs.version = NV_ENC_LOCK_BITSTREAM_VER;
        lockBs.outputBitstream = bitstreamBuf[ticketIdx];
        lockBs.doNotWait = 0;
        NVENCSTATUS lst = fn.nvEncLockBitstream(encoder, &lockBs);
        if (lst == NV_ENC_SUCCESS) {
            outIsKey = (lockBs.pictureType == NV_ENC_PIC_TYPE_IDR || lockBs.pictureType == NV_ENC_PIC_TYPE_I);
            if (lockBs.bitstreamSizeInBytes > 0 && lockBs.bitstreamBufferPtr) {
                const uint8_t* ptr = reinterpret_cast<const uint8_t*>(lockBs.bitstreamBufferPtr);
                outBytes.assign(ptr, ptr + lockBs.bitstreamSizeInBytes);
                ok = true;
            } else {
                errOut = "nvEncLockBitstream returned 0 bytes";
            }
            fn.nvEncUnlockBitstream(encoder, bitstreamBuf[ticketIdx]);
        } else {
            errOut = "nvEncLockBitstream failed (status=" + std::to_string((int)lst) + ")";
        }
        fn.nvEncUnmapInputResource(encoder, mappedRes);
        return ok;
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
            for (int i = 0; i < kAsyncDepth; ++i) {
                if (completionEvents[i]) {
                    if (fn.nvEncUnregisterAsyncEvent) {
                        NV_ENC_EVENT_PARAMS evP{};
                        evP.version = NV_ENC_EVENT_PARAMS_VER;
                        evP.completionEvent = completionEvents[i];
                        fn.nvEncUnregisterAsyncEvent(encoder, &evP);
                    }
                    CloseHandle(completionEvents[i]);
                    completionEvents[i] = nullptr;
                }
                if (bitstreamBuf[i]) {
                    fn.nvEncDestroyBitstreamBuffer(encoder, bitstreamBuf[i]);
                    bitstreamBuf[i] = nullptr;
                }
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

    void copy_last_to_rtx(ID3D11Device* rtxDev, ID3D11DeviceContext* rtxCtx, GpuScaler& scaler,
                          ID3D11Texture2D* nvencDst, int dstW, int dstH) {
        if (!hasValidFrame) return;
        if (sameAdapter) {
            if (srcW == dstW && srcH == dstH) {
                rtxCtx->CopyResource(nvencDst, lastCapTex.Get());
            } else {
                scaler.blit(rtxDev, rtxCtx, lastCapTex.Get(), nvencDst, dstW, dstH);
            }
        } else {
            if (srcW == dstW && srcH == dstH) {
                rtxCtx->CopyResource(nvencDst, rtxUploadTex.Get());
            } else {
                scaler.blit(rtxDev, rtxCtx, rtxUploadTex.Get(), nvencDst, dstW, dstH);
            }
        }
    }

    // Grab latest desktop texture onto rtxDev target slot (returns: 1=fresh, 0=repeat/skipped, -1=need_reattach)
    int grab_to_rtx(ID3D11Device* rtxDev, ID3D11DeviceContext* rtxCtx, GpuScaler& scaler,
                    ID3D11Texture2D* nvencDst, int dstW, int dstH, UINT timeoutMs,
                    int64_t* outPresentUs = nullptr, bool copyOnRepeat = true,
                    int64_t* outCopyUs = nullptr) {
        if (outPresentUs) *outPresentUs = 0;
        if (outCopyUs) *outCopyUs = 0;
        if (!dupl) return -1;
        ComPtr<IDXGIResource> res;
        DXGI_OUTDUPL_FRAME_INFO fi{};
        HRESULT hr = dupl->AcquireNextFrame(timeoutMs, &fi, &res);
        int64_t tCopyStart = now_us();
        bool fresh = false;
        if (hr == S_OK) {
            ComPtr<ID3D11Texture2D> frameTex;
            if (SUCCEEDED(res.As(&frameTex))) {
                capCtx->CopyResource(lastCapTex.Get(), frameTex.Get());
                hasValidFrame = true;
                fresh = (fi.LastPresentTime.QuadPart != 0 || fi.AccumulatedFrames > 0);
                if (outPresentUs && fi.LastPresentTime.QuadPart > 0) {
                    *outPresentUs = qpc_to_us(fi.LastPresentTime.QuadPart);
                }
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
        if (!fresh && !copyOnRepeat) return 0;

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
        if (outCopyUs) *outCopyUs = std::max<int64_t>(0, now_us() - tCopyStart);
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

// -------------------- Native Winsock2 UDP + 64-bit XOR-FEC Network Engine --------------------

static std::string base64_encode(const uint8_t* data, size_t len) {
    static const char kTab[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    out.reserve(((len + 2) / 3) * 4);
    for (size_t i = 0; i < len; i += 3) {
        uint32_t v = ((uint32_t)data[i]) << 16;
        if (i + 1 < len) v |= ((uint32_t)data[i + 1]) << 8;
        if (i + 2 < len) v |= ((uint32_t)data[i + 2]);
        out.push_back(kTab[(v >> 18) & 0x3F]);
        out.push_back(kTab[(v >> 12) & 0x3F]);
        out.push_back((i + 1 < len) ? kTab[(v >> 6) & 0x3F] : '=');
        out.push_back((i + 2 < len) ? kTab[v & 0x3F] : '=');
    }
    return out;
}

static std::string base64_decode(const std::string& in) {
    static const int8_t kDec[256] = {
        -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
        -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,62,-1,-1,-1,63,52,53,54,55,56,57,58,59,60,61,-1,-1,-1,-1,-1,-1,
        -1, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,-1,-1,-1,-1,-1,
        -1,26,27,28,29,30,31,32,33,34,35,36,37,38,39,40,41,42,43,44,45,46,47,48,49,50,51,-1,-1,-1,-1,-1,
        -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
        -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
        -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,
        -1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1,-1
    };
    std::string out;
    out.reserve((in.size() * 3) / 4);
    uint32_t val = 0;
    int valb = -8;
    for (unsigned char c : in) {
        if (c == '=') break;
        int d = kDec[c];
        if (d < 0) continue;
        val = (val << 6) | (uint32_t)d;
        valb += 6;
        if (valb >= 0) {
            out.push_back((char)((val >> valb) & 0xFF));
            valb -= 8;
        }
    }
    return out;
}

static bool hex_to_bytes16(const std::string& hex, uint8_t out[16]) {
    if (hex.size() < 32) return false;
    auto nib = [](char c) -> int {
        if (c >= '0' && c <= '9') return c - '0';
        if (c >= 'a' && c <= 'f') return c - 'a' + 10;
        if (c >= 'A' && c <= 'F') return c - 'A' + 10;
        return -1;
    };
    for (int i = 0; i < 16; ++i) {
        int hi = nib(hex[i * 2]);
        int lo = nib(hex[i * 2 + 1]);
        if (hi < 0 || lo < 0) return false;
        out[i] = (uint8_t)((hi << 4) | lo);
    }
    return true;
}

static std::string json_get_str(const std::string& line, const char* key) {
    std::string pat = std::string("\"") + key + "\"";
    auto p = line.find(pat);
    if (p == std::string::npos) return "";
    auto c = line.find(':', p + pat.size());
    if (c == std::string::npos) return "";
    auto q1 = line.find('"', c + 1);
    if (q1 == std::string::npos) return "";
    auto q2 = line.find('"', q1 + 1);
    if (q2 == std::string::npos) return "";
    return line.substr(q1 + 1, q2 - q1 - 1);
}

static int json_get_int(const std::string& line, const char* key, int defVal) {
    std::string pat = std::string("\"") + key + "\"";
    auto p = line.find(pat);
    if (p == std::string::npos) return defVal;
    auto c = line.find(':', p + pat.size());
    if (c == std::string::npos) return defVal;
    return std::atoi(line.c_str() + c + 1);
}

static bool ct_eq(const uint8_t* a, const uint8_t* b, size_t n) {
    uint8_t diff = 0;
    for (size_t i = 0; i < n; ++i) diff |= (uint8_t)(a[i] ^ b[i]);
    return diff == 0;
}

static std::atomic<bool> g_stop{false};
static std::atomic<bool> g_force_idr{false};
static std::atomic<int64_t> g_idr_req_us{0};
static std::atomic<int> g_pending_bitrate{0};
static std::atomic<int> g_fec_group_size{4}; // Adaptive FEC: 0=off (lossless LAN), 2=high, 4=balanced, 6=light
static std::atomic<int> g_udp_pacing_kbps{0}; // SCReAM/GCC dynamic token-bucket packet pacing rate (kbps)
static std::condition_variable* g_raw_cv_ptr = nullptr;
static std::condition_variable* g_async_cv_ptr = nullptr;
static std::condition_variable* g_out_cv_ptr = nullptr;

static void notify_pipeline_wake() {
    if (g_raw_cv_ptr) g_raw_cv_ptr->notify_all();
    if (g_async_cv_ptr) g_async_cv_ptr->notify_all();
    if (g_out_cv_ptr) g_out_cv_ptr->notify_all();
}

// -------------------- Self-Contained MD5 / SHA-1 / HMAC-SHA1 for RFC 5766 Cloudflare TURN --------------------

static inline uint32_t rotl32(uint32_t x, int n) { return (x << n) | (x >> (32 - n)); }

static void md5_digest(const uint8_t* data, size_t len, uint8_t out[16]) {
    static const uint32_t kS[64] = {
        7,12,17,22,7,12,17,22,7,12,17,22,7,12,17,22,
        5,9,14,20,5,9,14,20,5,9,14,20,5,9,14,20,
        4,11,16,23,4,11,16,23,4,11,16,23,4,11,16,23,
        6,10,15,21,6,10,15,21,6,10,15,21,6,10,15,21
    };
    static const uint32_t kK[64] = {
        0xd76aa478,0xe8c7b756,0x242070db,0xc1bdceee,0xf57c0faf,0x4787c62a,0xa8304613,0xfd469501,
        0x698098d8,0x8b44f7af,0xffff5bb1,0x895cd7be,0x6b901122,0xfd987193,0xa679438e,0x49b40821,
        0xf61e2562,0xc040b340,0x265e5a51,0xe9b6c7aa,0xd62f105d,0x02441453,0xd8a1e681,0xe7d3fbc8,
        0x21e1cde6,0xc33707d6,0xf4d50d87,0x455a14ed,0xa9e3e905,0xfcefa3f8,0x676f02d9,0x8d2a4c8a,
        0xfffa3942,0x8771f681,0x6d9d6122,0xfde5380c,0xa4beea44,0x4bdecfa9,0xf6bb4b60,0xbebfbc70,
        0x289b7ec6,0xeaa127fa,0xd4ef3085,0x04881d05,0xd9d4d039,0xe6db99e5,0x1fa27cf8,0xc4ac5665,
        0xf4292244,0x432aff97,0xab9423a7,0xfc93a039,0x655b59c3,0x8f0ccc92,0xffeff47d,0x85845dd1,
        0x6fa87e4f,0xfe2ce6e0,0xa3014314,0x4e0811a1,0xf7537e82,0xbd3af235,0x2ad7d2bb,0xeb86d391
    };
    uint32_t a0 = 0x67452301, b0 = 0xefcdab89, c0 = 0x98badcfe, d0 = 0x10325476;
    size_t padLen = ((len + 8) / 64 + 1) * 64;
    std::vector<uint8_t> msg(padLen, 0);
    if (len > 0) std::memcpy(msg.data(), data, len);
    msg[len] = 0x80;
    uint64_t bitLen = (uint64_t)len * 8ULL;
    for (int i = 0; i < 8; ++i) msg[padLen - 8 + i] = (uint8_t)((bitLen >> (8 * i)) & 0xFF);
    for (size_t off = 0; off < padLen; off += 64) {
        uint32_t M[16];
        for (int i = 0; i < 16; ++i) {
            M[i] = (uint32_t)msg[off + i * 4]
                 | ((uint32_t)msg[off + i * 4 + 1] << 8)
                 | ((uint32_t)msg[off + i * 4 + 2] << 16)
                 | ((uint32_t)msg[off + i * 4 + 3] << 24);
        }
        uint32_t A = a0, B = b0, C = c0, D = d0;
        for (uint32_t i = 0; i < 64; ++i) {
            uint32_t F, g;
            if (i < 16)      { F = (B & C) | ((~B) & D); g = i; }
            else if (i < 32) { F = (D & B) | ((~D) & C); g = (5 * i + 1) & 15; }
            else if (i < 48) { F = B ^ C ^ D;            g = (3 * i + 5) & 15; }
            else             { F = C ^ (B | (~D));       g = (7 * i) & 15; }
            F = F + A + kK[i] + M[g];
            A = D; D = C; C = B; B = B + rotl32(F, (int)kS[i]);
        }
        a0 += A; b0 += B; c0 += C; d0 += D;
    }
    uint32_t st[4] = {a0, b0, c0, d0};
    for (int i = 0; i < 4; ++i) {
        out[i * 4 + 0] = (uint8_t)(st[i] & 0xFF);
        out[i * 4 + 1] = (uint8_t)((st[i] >> 8) & 0xFF);
        out[i * 4 + 2] = (uint8_t)((st[i] >> 16) & 0xFF);
        out[i * 4 + 3] = (uint8_t)((st[i] >> 24) & 0xFF);
    }
}

static void sha1_digest(const uint8_t* data, size_t len, uint8_t out[20]) {
    uint32_t h0 = 0x67452301, h1 = 0xEFCDAB89, h2 = 0x98BADCFE, h3 = 0x10325476, h4 = 0xC3D2E1F0;
    size_t padLen = ((len + 8) / 64 + 1) * 64;
    std::vector<uint8_t> msg(padLen, 0);
    if (len > 0) std::memcpy(msg.data(), data, len);
    msg[len] = 0x80;
    uint64_t bitLen = (uint64_t)len * 8ULL;
    for (int i = 0; i < 8; ++i) msg[padLen - 1 - i] = (uint8_t)((bitLen >> (8 * i)) & 0xFF);
    for (size_t off = 0; off < padLen; off += 64) {
        uint32_t w[80];
        for (int i = 0; i < 16; ++i) {
            w[i] = ((uint32_t)msg[off + i * 4] << 24)
                 | ((uint32_t)msg[off + i * 4 + 1] << 16)
                 | ((uint32_t)msg[off + i * 4 + 2] << 8)
                 | ((uint32_t)msg[off + i * 4 + 3]);
        }
        for (int i = 16; i < 80; ++i) w[i] = rotl32(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1);
        uint32_t a = h0, b = h1, c = h2, d = h3, e = h4;
        for (int i = 0; i < 80; ++i) {
            uint32_t f, k;
            if (i < 20)      { f = (b & c) | ((~b) & d); k = 0x5A827999; }
            else if (i < 40) { f = b ^ c ^ d;            k = 0x6ED9EBA1; }
            else if (i < 60) { f = (b & c) | (b & d) | (c & d); k = 0x8F1BBCDC; }
            else             { f = b ^ c ^ d;            k = 0xCA62C1D6; }
            uint32_t tmp = rotl32(a, 5) + f + e + k + w[i];
            e = d; d = c; c = rotl32(b, 30); b = a; a = tmp;
        }
        h0 += a; h1 += b; h2 += c; h3 += d; h4 += e;
    }
    uint32_t h[5] = {h0, h1, h2, h3, h4};
    for (int i = 0; i < 5; ++i) {
        out[i * 4 + 0] = (uint8_t)((h[i] >> 24) & 0xFF);
        out[i * 4 + 1] = (uint8_t)((h[i] >> 16) & 0xFF);
        out[i * 4 + 2] = (uint8_t)((h[i] >> 8) & 0xFF);
        out[i * 4 + 3] = (uint8_t)(h[i] & 0xFF);
    }
}

static void hmac_sha1(const uint8_t* key, size_t keyLen, const uint8_t* msg, size_t msgLen, uint8_t out[20]) {
    uint8_t kBlock[64]{};
    if (keyLen > 64) {
        sha1_digest(key, keyLen, kBlock);
    } else if (keyLen > 0) {
        std::memcpy(kBlock, key, keyLen);
    }
    std::vector<uint8_t> inner(64 + msgLen);
    for (int i = 0; i < 64; ++i) inner[i] = kBlock[i] ^ 0x36;
    if (msgLen > 0) std::memcpy(inner.data() + 64, msg, msgLen);
    uint8_t innerHash[20];
    sha1_digest(inner.data(), inner.size(), innerHash);
    uint8_t outer[64 + 20];
    for (int i = 0; i < 64; ++i) outer[i] = kBlock[i] ^ 0x5C;
    std::memcpy(outer + 64, innerHash, 20);
    sha1_digest(outer, sizeof(outer), out);
}

static bool is_public_ipv4(const in_addr& a) {
    uint32_t ip = ntohl(a.s_addr);
    uint8_t b0 = (uint8_t)((ip >> 24) & 0xFF);
    uint8_t b1 = (uint8_t)((ip >> 16) & 0xFF);
    if (b0 == 0 || b0 == 10 || b0 == 127) return false;
    if (b0 == 172 && b1 >= 16 && b1 <= 31) return false;
    if (b0 == 192 && b1 == 168) return false;
    if (b0 == 169 && b1 == 254) return false;
    return true;
}

static void stun_init_header(std::vector<uint8_t>& buf, uint16_t msgType, uint32_t seqTag) {
    buf.resize(20, 0);
    buf[0] = (uint8_t)((msgType >> 8) & 0xFF);
    buf[1] = (uint8_t)(msgType & 0xFF);
    buf[4] = 0x21; buf[5] = 0x12; buf[6] = 0xA4; buf[7] = 0x42;
    int64_t t = now_us();
    std::memcpy(buf.data() + 8, &t, 8);
    buf[16] = (uint8_t)((seqTag >> 24) & 0xFF);
    buf[17] = (uint8_t)((seqTag >> 16) & 0xFF);
    buf[18] = (uint8_t)((seqTag >> 8) & 0xFF);
    buf[19] = (uint8_t)(seqTag & 0xFF);
}

static void stun_append_attr(std::vector<uint8_t>& buf, uint16_t attrType, const void* val, size_t len) {
    size_t oldSz = buf.size();
    size_t padded = (len + 3) & ~size_t(3);
    buf.resize(oldSz + 4 + padded, 0);
    buf[oldSz + 0] = (uint8_t)((attrType >> 8) & 0xFF);
    buf[oldSz + 1] = (uint8_t)(attrType & 0xFF);
    buf[oldSz + 2] = (uint8_t)((len >> 8) & 0xFF);
    buf[oldSz + 3] = (uint8_t)(len & 0xFF);
    if (len > 0 && val) std::memcpy(buf.data() + oldSz + 4, val, len);
}

static void stun_append_xor_addr(std::vector<uint8_t>& buf, uint16_t attrType, const sockaddr_in& addr) {
    uint8_t v[8]{};
    v[0] = 0;
    v[1] = 0x01; // IPv4
    uint16_t xp = (uint16_t)(ntohs(addr.sin_port) ^ 0x2112);
    v[2] = (uint8_t)((xp >> 8) & 0xFF);
    v[3] = (uint8_t)(xp & 0xFF);
    const uint8_t* ipb = reinterpret_cast<const uint8_t*>(&addr.sin_addr);
    v[4] = ipb[0] ^ 0x21;
    v[5] = ipb[1] ^ 0x12;
    v[6] = ipb[2] ^ 0xA4;
    v[7] = ipb[3] ^ 0x42;
    stun_append_attr(buf, attrType, v, sizeof(v));
}

static void stun_finalize_unsigned(std::vector<uint8_t>& buf) {
    uint16_t mlen = (uint16_t)(buf.size() - 20);
    buf[2] = (uint8_t)((mlen >> 8) & 0xFF);
    buf[3] = (uint8_t)(mlen & 0xFF);
}

static void stun_sign_long_term(std::vector<uint8_t>& buf, const std::string& user,
                                const std::string& realm, const std::string& nonce, const uint8_t key16[16]) {
    stun_append_attr(buf, 0x0006, user.data(), user.size());
    stun_append_attr(buf, 0x0014, realm.data(), realm.size());
    stun_append_attr(buf, 0x0015, nonce.data(), nonce.size());
    // RFC 5389 §15.4: Message Length includes MESSAGE-INTEGRITY (24 bytes) before computing HMAC-SHA1
    uint16_t lenWithMi = (uint16_t)((buf.size() - 20) + 24);
    buf[2] = (uint8_t)((lenWithMi >> 8) & 0xFF);
    buf[3] = (uint8_t)(lenWithMi & 0xFF);
    uint8_t mac[20];
    hmac_sha1(key16, 16, buf.data(), buf.size(), mac);
    stun_append_attr(buf, 0x0008, mac, sizeof(mac));
}

static bool stun_parse_xor_addr(const uint8_t* val, int alen, sockaddr_in& outAddr, std::string* outIp = nullptr, int* outPort = nullptr) {
    if (alen < 8 || val[1] != 0x01) return false;
    uint16_t xp = (uint16_t)(((val[2] << 8) | val[3]) ^ 0x2112);
    uint8_t ipb[4] = {
        (uint8_t)(val[4] ^ 0x21), (uint8_t)(val[5] ^ 0x12),
        (uint8_t)(val[6] ^ 0xA4), (uint8_t)(val[7] ^ 0x42)
    };
    outAddr = {};
    outAddr.sin_family = AF_INET;
    outAddr.sin_port = htons(xp);
    std::memcpy(&outAddr.sin_addr, ipb, 4);
    if (outIp) {
        char s[32];
        std::snprintf(s, sizeof(s), "%u.%u.%u.%u", ipb[0], ipb[1], ipb[2], ipb[3]);
        *outIp = s;
    }
    if (outPort) *outPort = xp;
    return true;
}

struct NativeUdpTransport {
    static constexpr uint8_t PKT_HELLO = 1;
    static constexpr uint8_t PKT_HELLO_ACK = 2;
    static constexpr uint8_t PKT_VIDEO_CHUNK = 3;
    static constexpr uint8_t PKT_CONTROL = 4;
    static constexpr uint8_t PKT_CONTROL_REPLY = 5;
    static constexpr uint8_t PKT_NACK_KF = 6;
    static constexpr uint8_t PKT_BYE = 7;
    static constexpr uint8_t PKT_FEC_PARITY = 8;
    static constexpr size_t kHeaderLen = 13;
    static constexpr size_t kMaxChunkData = 1152;
    static constexpr size_t kFecGroupSize = 4;
    static constexpr uint16_t kTurnChannel = 0x4000;

    std::mutex mtx;
    std::mutex sendMtx;
    SOCKET sock = INVALID_SOCKET;
    uint16_t localPort = 0;
    uint8_t token[16]{};
    bool isLan = true;
    std::string streamInfoJson;
    std::vector<sockaddr_in> punchTargets;
    sockaddr_in peerAddr{};
    std::atomic<bool> running{false};
    std::atomic<bool> peerConnected{false};
    std::atomic<uint64_t> udpPacketsSent{0};
    uint32_t frameId = 0;
    uint32_t ctrlSeq = 0;
    std::thread rxThread;
    std::thread punchThread;

    // RFC 5766 Cloudflare Realtime TURN UDP Relay state (dual-path: LAN/Direct stays 0-overhead!)
    bool turnActive = false;
    sockaddr_in turnServerAddr{};
    sockaddr_in turnPeerAddr{};
    bool turnHasPeer = false;
    std::string turnUser;
    std::string turnRealm;
    std::string turnNonce;
    uint8_t turnKey16[16]{};
    std::atomic<bool> peerViaTurn{false};
    std::atomic<bool> turnChannelBound{false};
    std::atomic<uint32_t> turnTxSeq{1};

    static void stun_discover(SOCKET s, std::string& outIp, int& outPort) {
        outIp.clear();
        outPort = 0;
        const char* hosts[2] = {"stun.l.google.com", "stun.cloudflare.com"};
        const char* ports[2] = {"19302", "3478"};
        DWORD tv = 450;
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&tv), sizeof(tv));
        for (int idx = 0; idx < 2; ++idx) {
            addrinfo hints{};
            hints.ai_family = AF_INET;
            hints.ai_socktype = SOCK_DGRAM;
            addrinfo* res = nullptr;
            if (getaddrinfo(hosts[idx], ports[idx], &hints, &res) != 0 || !res) continue;
            uint8_t req[20]{};
            req[0] = 0x00; req[1] = 0x01;
            req[4] = 0x21; req[5] = 0x12; req[6] = 0xA4; req[7] = 0x42;
            int64_t t = now_us();
            std::memcpy(req + 8, &t, 8);
            req[16] = 0x46; req[17] = 0x42; req[18] = 0x37; req[19] = (uint8_t)idx;
            sendto(s, reinterpret_cast<const char*>(req), sizeof(req), 0, res->ai_addr, (int)res->ai_addrlen);
            freeaddrinfo(res);
            uint8_t buf[512];
            sockaddr_in from{};
            int flen = sizeof(from);
            int n = recvfrom(s, reinterpret_cast<char*>(buf), sizeof(buf), 0, reinterpret_cast<sockaddr*>(&from), &flen);
            if (n >= 20 && buf[0] == 0x01 && buf[1] == 0x01 && buf[4] == 0x21 && buf[5] == 0x12 && buf[6] == 0xA4 && buf[7] == 0x42) {
                int mlen = (buf[2] << 8) | buf[3];
                int end = std::min(n, 20 + mlen);
                int pos = 20;
                while (pos + 4 <= end) {
                    int atype = (buf[pos] << 8) | buf[pos + 1];
                    int alen = (buf[pos + 2] << 8) | buf[pos + 3];
                    pos += 4;
                    if (pos + alen > end) break;
                    if (atype == 0x0020 && alen >= 8 && buf[pos + 1] == 0x01) {
                        uint16_t xp = (uint16_t)(((buf[pos + 2] << 8) | buf[pos + 3]) ^ 0x2112);
                        char ipb[32];
                        std::snprintf(ipb, sizeof(ipb), "%u.%u.%u.%u",
                            (unsigned)(buf[pos + 4] ^ 0x21), (unsigned)(buf[pos + 5] ^ 0x12),
                            (unsigned)(buf[pos + 6] ^ 0xA4), (unsigned)(buf[pos + 7] ^ 0x42));
                        outIp = ipb;
                        outPort = xp;
                        return;
                    }
                    if (atype == 0x0001 && alen >= 8 && buf[pos + 1] == 0x01) {
                        uint16_t mp = (uint16_t)((buf[pos + 2] << 8) | buf[pos + 3]);
                        char ipb[32];
                        std::snprintf(ipb, sizeof(ipb), "%u.%u.%u.%u",
                            (unsigned)buf[pos + 4], (unsigned)buf[pos + 5],
                            (unsigned)buf[pos + 6], (unsigned)buf[pos + 7]);
                        outIp = ipb;
                        outPort = mp;
                        return;
                    }
                    pos += (alen + 3) & ~3;
                }
            }
        }
    }

    void send_raw_to(const uint8_t* data, size_t len, const sockaddr_in& dst) {
        std::lock_guard<std::mutex> lk(sendMtx);
        if (sock == INVALID_SOCKET) return;
        sendto(sock, reinterpret_cast<const char*>(data), (int)len, 0,
               reinterpret_cast<const sockaddr*>(&dst), sizeof(dst));
    }

    void send_peer_packet(const uint8_t* data, size_t len, const sockaddr_in& directDst) {
        if (!peerViaTurn.load()) {
            send_raw_to(data, len, directDst);
            return;
        }
        if (turnChannelBound.load()) {
            uint8_t cd[4 + 2048];
            if (len <= 2048) {
                cd[0] = (uint8_t)((kTurnChannel >> 8) & 0xFF);
                cd[1] = (uint8_t)(kTurnChannel & 0xFF);
                cd[2] = (uint8_t)((len >> 8) & 0xFF);
                cd[3] = (uint8_t)(len & 0xFF);
                std::memcpy(cd + 4, data, len);
                send_raw_to(cd, 4 + len, turnServerAddr);
                return;
            }
        }
        sockaddr_in tPeer{};
        {
            std::lock_guard<std::mutex> lk(mtx);
            tPeer = turnPeerAddr;
        }
        std::vector<uint8_t> ind;
        stun_init_header(ind, 0x0016, ++turnTxSeq); // TURN Send Indication
        stun_append_xor_addr(ind, 0x0012, tPeer);
        stun_append_attr(ind, 0x0013, data, len);
        stun_finalize_unsigned(ind);
        send_raw_to(ind.data(), ind.size(), turnServerAddr);
    }

    void send_turn_channel_bind(const sockaddr_in& pAddr) {
        std::string u, r, n;
        uint8_t k[16];
        {
            std::lock_guard<std::mutex> lk(mtx);
            if (!turnActive) return;
            u = turnUser; r = turnRealm; n = turnNonce;
            std::memcpy(k, turnKey16, 16);
        }
        std::vector<uint8_t> req;
        stun_init_header(req, 0x0009, ++turnTxSeq); // ChannelBind Request
        uint8_t ch[4] = {(uint8_t)((kTurnChannel >> 8) & 0xFF), (uint8_t)(kTurnChannel & 0xFF), 0, 0};
        stun_append_attr(req, 0x000C, ch, 4); // CHANNEL-NUMBER
        stun_append_xor_addr(req, 0x0012, pAddr);
        stun_sign_long_term(req, u, r, n, k);
        send_raw_to(req.data(), req.size(), turnServerAddr);
    }

    void send_turn_refresh(uint32_t lifetimeSec) {
        std::string u, r, n;
        uint8_t k[16];
        {
            std::lock_guard<std::mutex> lk(mtx);
            if (!turnActive) return;
            u = turnUser; r = turnRealm; n = turnNonce;
            std::memcpy(k, turnKey16, 16);
        }
        std::vector<uint8_t> req;
        stun_init_header(req, 0x0004, ++turnTxSeq); // Refresh Request
        uint8_t lt[4] = {
            (uint8_t)((lifetimeSec >> 24) & 0xFF), (uint8_t)((lifetimeSec >> 16) & 0xFF),
            (uint8_t)((lifetimeSec >> 8) & 0xFF), (uint8_t)(lifetimeSec & 0xFF)
        };
        stun_append_attr(req, 0x000D, lt, 4);
        stun_sign_long_term(req, u, r, n, k);
        send_raw_to(req.data(), req.size(), turnServerAddr);
    }

    bool turn_allocate_and_permit(SOCKET s, const std::string& tHost, int tPort,
                                  const std::string& tUser, const std::string& tPass,
                                  const std::vector<in_addr>& permAddrs,
                                  std::string& outRelayIp, int& outRelayPort,
                                  std::string& outStunIp, int& outStunPort) {
        outRelayIp.clear();
        outRelayPort = 0;
        if (tHost.empty() || tPort <= 0 || tUser.empty() || tPass.empty()) return false;
        addrinfo hints{};
        hints.ai_family = AF_INET;
        hints.ai_socktype = SOCK_DGRAM;
        addrinfo* res = nullptr;
        char portStr[16];
        std::snprintf(portStr, sizeof(portStr), "%d", tPort);
        if (getaddrinfo(tHost.c_str(), portStr, &hints, &res) != 0 || !res) return false;
        sockaddr_in srv{};
        std::memcpy(&srv, res->ai_addr, sizeof(srv));
        freeaddrinfo(res);

        DWORD tv = 650;
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&tv), sizeof(tv));

        // 1. Unauthenticated Allocate Request -> capture 401 REALM + NONCE
        std::vector<uint8_t> req1;
        stun_init_header(req1, 0x0003, ++turnTxSeq);
        uint8_t protoUdp[4] = {17, 0, 0, 0};
        stun_append_attr(req1, 0x0019, protoUdp, 4); // REQUESTED-TRANSPORT = UDP
        stun_finalize_unsigned(req1);
        sendto(s, reinterpret_cast<const char*>(req1.data()), (int)req1.size(), 0,
               reinterpret_cast<const sockaddr*>(&srv), sizeof(srv));

        std::string realm, nonce;
        uint8_t buf[1024];
        for (int tries = 0; tries < 3 && realm.empty(); ++tries) {
            sockaddr_in from{};
            int flen = sizeof(from);
            int n = recvfrom(s, reinterpret_cast<char*>(buf), sizeof(buf), 0, reinterpret_cast<sockaddr*>(&from), &flen);
            if (n < 20) break;
            if (buf[4] != 0x21 || buf[5] != 0x12 || buf[6] != 0xA4 || buf[7] != 0x42) continue;
            uint16_t mtype = (uint16_t)((buf[0] << 8) | buf[1]);
            int mlen = (buf[2] << 8) | buf[3];
            int end = std::min(n, 20 + mlen);
            if (mtype != 0x0113) continue; // Allocate Error Response (401)
            int pos = 20;
            while (pos + 4 <= end) {
                uint16_t atype = (uint16_t)((buf[pos] << 8) | buf[pos + 1]);
                int alen = (buf[pos + 2] << 8) | buf[pos + 3];
                pos += 4;
                if (pos + alen > end) break;
                if (atype == 0x0014) realm.assign(reinterpret_cast<const char*>(buf + pos), (size_t)alen);
                else if (atype == 0x0015) nonce.assign(reinterpret_cast<const char*>(buf + pos), (size_t)alen);
                pos += (alen + 3) & ~3;
            }
        }
        if (realm.empty() || nonce.empty()) return false;

        // 2. Compute RFC 5389 long-term key = MD5(user:realm:pass) and send authenticated Allocate
        std::string ha1In = tUser + ":" + realm + ":" + tPass;
        uint8_t key16[16];
        md5_digest(reinterpret_cast<const uint8_t*>(ha1In.data()), ha1In.size(), key16);

        std::vector<uint8_t> req2;
        stun_init_header(req2, 0x0003, ++turnTxSeq);
        stun_append_attr(req2, 0x0019, protoUdp, 4);
        uint8_t lt600[4] = {0, 0, 0x02, 0x58}; // 600s
        stun_append_attr(req2, 0x000D, lt600, 4);
        stun_sign_long_term(req2, tUser, realm, nonce, key16);
        sendto(s, reinterpret_cast<const char*>(req2.data()), (int)req2.size(), 0,
               reinterpret_cast<const sockaddr*>(&srv), sizeof(srv));

        bool allocOk = false;
        for (int tries = 0; tries < 3 && !allocOk; ++tries) {
            sockaddr_in from{};
            int flen = sizeof(from);
            int n = recvfrom(s, reinterpret_cast<char*>(buf), sizeof(buf), 0, reinterpret_cast<sockaddr*>(&from), &flen);
            if (n < 20) break;
            if (buf[4] != 0x21 || buf[5] != 0x12 || buf[6] != 0xA4 || buf[7] != 0x42) continue;
            uint16_t mtype = (uint16_t)((buf[0] << 8) | buf[1]);
            int mlen = (buf[2] << 8) | buf[3];
            int end = std::min(n, 20 + mlen);
            if (mtype != 0x0103) continue; // Allocate Success Response
            int pos = 20;
            while (pos + 4 <= end) {
                uint16_t atype = (uint16_t)((buf[pos] << 8) | buf[pos + 1]);
                int alen = (buf[pos + 2] << 8) | buf[pos + 3];
                pos += 4;
                if (pos + alen > end) break;
                sockaddr_in parsed{};
                if (atype == 0x0016) {
                    if (stun_parse_xor_addr(buf + pos, alen, parsed, &outRelayIp, &outRelayPort)) allocOk = true;
                } else if (atype == 0x0020 && outStunIp.empty()) {
                    stun_parse_xor_addr(buf + pos, alen, parsed, &outStunIp, &outStunPort);
                }
                pos += (alen + 3) & ~3;
            }
        }
        if (!allocOk || outRelayIp.empty() || outRelayPort <= 0) return false;

        turnActive = true;
        turnServerAddr = srv;
        turnUser = tUser;
        turnRealm = realm;
        turnNonce = nonce;
        std::memcpy(turnKey16, key16, 16);
        turnHasPeer = false;
        peerViaTurn.store(false);
        turnChannelBound.store(false);

        // 3. CreatePermission for all known public client IPs (port is ignored per RFC 5766 §9.1 -> works on Symmetric CG-NAT!)
        if (!permAddrs.empty()) {
            std::vector<uint8_t> perm;
            stun_init_header(perm, 0x0008, ++turnTxSeq); // CreatePermission Request
            for (const auto& ip : permAddrs) {
                sockaddr_in pa{};
                pa.sin_family = AF_INET;
                pa.sin_addr = ip;
                pa.sin_port = 0;
                stun_append_xor_addr(perm, 0x0012, pa);
            }
            stun_sign_long_term(perm, tUser, realm, nonce, key16);
            sendto(s, reinterpret_cast<const char*>(perm.data()), (int)perm.size(), 0,
                   reinterpret_cast<const sockaddr*>(&srv), sizeof(srv));
            // Wait briefly for 0x0108 CreatePermission Success
            DWORD ptv = 450;
            setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&ptv), sizeof(ptv));
            sockaddr_in from{};
            int flen = sizeof(from);
            recvfrom(s, reinterpret_cast<char*>(buf), sizeof(buf), 0, reinterpret_cast<sockaddr*>(&from), &flen);
        }
        return true;
    }

    void send_control_reply_json(const std::string& jsonTxt) {
        if (!peerConnected.load()) return;
        sockaddr_in dst{};
        uint32_t seq = 0;
        {
            std::lock_guard<std::mutex> lk(mtx);
            dst = peerAddr;
            seq = ++ctrlSeq;
        }
        std::vector<uint8_t> pkt(kHeaderLen + 4 + jsonTxt.size());
        pkt[0] = 'F'; pkt[1] = 'B'; pkt[2] = '6'; pkt[3] = 'U';
        pkt[4] = PKT_CONTROL_REPLY;
        std::memcpy(pkt.data() + 5, token, 8);
        pkt[13] = (uint8_t)((seq >> 24) & 0xFF);
        pkt[14] = (uint8_t)((seq >> 16) & 0xFF);
        pkt[15] = (uint8_t)((seq >> 8) & 0xFF);
        pkt[16] = (uint8_t)(seq & 0xFF);
        std::memcpy(pkt.data() + 17, jsonTxt.data(), jsonTxt.size());
        send_peer_packet(pkt.data(), pkt.size(), dst);
    }

    void stop() {
        if (!running.exchange(false) && sock == INVALID_SOCKET) return;
        if (peerConnected.exchange(false)) {
            uint8_t bye[kHeaderLen];
            bye[0] = 'F'; bye[1] = 'B'; bye[2] = '6'; bye[3] = 'U';
            bye[4] = PKT_BYE;
            std::memcpy(bye + 5, token, 8);
            sockaddr_in dst{};
            {
                std::lock_guard<std::mutex> lk(mtx);
                dst = peerAddr;
            }
            send_peer_packet(bye, sizeof(bye), dst);
        }
        if (turnActive && sock != INVALID_SOCKET) {
            send_turn_refresh(0);
        }
        turnActive = false;
        turnHasPeer = false;
        peerViaTurn.store(false);
        turnChannelBound.store(false);
        {
            std::lock_guard<std::mutex> lk(sendMtx);
            if (sock != INVALID_SOCKET) {
                closesocket(sock);
                sock = INVALID_SOCKET;
            }
        }
        if (punchThread.joinable()) punchThread.join();
        if (rxThread.joinable()) rxThread.join();
    }

    bool start(const std::string& tokenHex, int bindPort, bool preferLan,
               const std::string& peersCsv, const std::string& infoJson,
               const std::string& bindIp = "",
               const std::string& tHost = "", int tPort = 0,
               const std::string& tUser = "", const std::string& tPass = "",
               const std::string& permIpsCsv = "") {
        stop();
        if (!hex_to_bytes16(tokenHex, token)) {
            emit_json("{\"type\":\"udp_error\",\"error\":\"invalid_token\"}");
            return false;
        }
        isLan = preferLan;
        streamInfoJson = infoJson;
        punchTargets.clear();
        std::vector<in_addr> permAddrs;
        auto add_perm_ip = [&](const in_addr& ip) {
            if (!is_public_ipv4(ip)) return;
            for (const auto& ex : permAddrs) {
                if (ex.s_addr == ip.s_addr) return;
            }
            permAddrs.push_back(ip);
        };
        if (!peersCsv.empty()) {
            size_t startPos = 0;
            while (startPos < peersCsv.size()) {
                size_t comma = peersCsv.find(',', startPos);
                std::string item = (comma == std::string::npos) ? peersCsv.substr(startPos) : peersCsv.substr(startPos, comma - startPos);
                startPos = (comma == std::string::npos) ? peersCsv.size() : comma + 1;
                size_t col = item.rfind(':');
                if (col != std::string::npos && col > 0) {
                    std::string ipStr = item.substr(0, col);
                    int p = std::atoi(item.substr(col + 1).c_str());
                    if (p >= 1 && p <= 65535) {
                        sockaddr_in a{};
                        a.sin_family = AF_INET;
                        a.sin_port = htons((uint16_t)p);
                        if (inet_pton(AF_INET, ipStr.c_str(), &a.sin_addr) == 1) {
                            punchTargets.push_back(a);
                            add_perm_ip(a.sin_addr);
                        }
                    }
                }
            }
        }
        if (!permIpsCsv.empty()) {
            size_t startPos = 0;
            while (startPos < permIpsCsv.size()) {
                size_t comma = permIpsCsv.find(',', startPos);
                std::string ipStr = (comma == std::string::npos) ? permIpsCsv.substr(startPos) : permIpsCsv.substr(startPos, comma - startPos);
                startPos = (comma == std::string::npos) ? permIpsCsv.size() : comma + 1;
                in_addr a{};
                if (!ipStr.empty() && inet_pton(AF_INET, ipStr.c_str(), &a) == 1) {
                    add_perm_ip(a);
                }
            }
        }

        SOCKET s = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        if (s == INVALID_SOCKET) {
            emit_json("{\"type\":\"udp_error\",\"error\":\"socket_create_failed\"}");
            return false;
        }
        int sndBuf = 2 * 1024 * 1024;
        int rcvBuf = 512 * 1024;
        setsockopt(s, SOL_SOCKET, SO_SNDBUF, reinterpret_cast<const char*>(&sndBuf), sizeof(sndBuf));
        setsockopt(s, SOL_SOCKET, SO_RCVBUF, reinterpret_cast<const char*>(&rcvBuf), sizeof(rcvBuf));
        // DSCP AF41 (34 -> TOS 0x88) maps to Wi-Fi WMM AC_VI (Video) so consumer Wi-Fi 6 routers
        // never police/drop sustained 8-12 Mbps 60 FPS video bursts (unlike AC_VO / 0xB8).
        int dscpVideo = 0x88;
        setsockopt(s, IPPROTO_IP, IP_TOS, reinterpret_cast<const char*>(&dscpVideo), sizeof(dscpVideo));
        BOOL reuse = TRUE;
        setsockopt(s, SOL_SOCKET, SO_REUSEADDR, reinterpret_cast<const char*>(&reuse), sizeof(reuse));

        sockaddr_in bindAddr{};
        bindAddr.sin_family = AF_INET;
        bindAddr.sin_addr.s_addr = INADDR_ANY;
        if (!bindIp.empty()) {
            in_addr specific{};
            if (inet_pton(AF_INET, bindIp.c_str(), &specific) == 1) {
                bindAddr.sin_addr = specific;
            }
        }
        bindAddr.sin_port = htons((uint16_t)(bindPort > 0 && bindPort <= 65535 ? bindPort : 0));
        if (bind(s, reinterpret_cast<sockaddr*>(&bindAddr), sizeof(bindAddr)) == SOCKET_ERROR) {
            // Fall back to INADDR_ANY + ephemeral port if requested fixed IP/port was unavailable
            bindAddr.sin_addr.s_addr = INADDR_ANY;
            bindAddr.sin_port = 0;
            if (bind(s, reinterpret_cast<sockaddr*>(&bindAddr), sizeof(bindAddr)) == SOCKET_ERROR) {
                closesocket(s);
                emit_json("{\"type\":\"udp_error\",\"error\":\"socket_bind_failed\"}");
                return false;
            }
        }
        sockaddr_in actual{};
        int alen = sizeof(actual);
        getsockname(s, reinterpret_cast<sockaddr*>(&actual), &alen);
        localPort = ntohs(actual.sin_port);

        std::string pubIp;
        int pubPort = 0;
        std::string relayIp;
        int relayPort = 0;
        if (!preferLan) {
            if (!tHost.empty() && tPort > 0 && !tUser.empty() && !tPass.empty()) {
                turn_allocate_and_permit(s, tHost, tPort, tUser, tPass, permAddrs, relayIp, relayPort, pubIp, pubPort);
            }
            if (pubIp.empty()) {
                stun_discover(s, pubIp, pubPort);
            }
        }
        DWORD tv = 250;
        setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&tv), sizeof(tv));

        sock = s;
        frameId = 0;
        ctrlSeq = 0;
        peerConnected.store(false);
        running.store(true);

        emit_json(
            std::string("{\"type\":\"udp_ready\",\"port\":") + std::to_string(localPort) +
            ",\"public_ip\":\"" + json_escape(pubIp) +
            "\",\"public_port\":" + std::to_string(pubPort) +
            ",\"relay_ip\":\"" + json_escape(relayIp) +
            "\",\"relay_port\":" + std::to_string(relayPort) + "}"
        );

        punchThread = std::thread([this]() {
            uint8_t hello[kHeaderLen + 16];
            hello[0] = 'F'; hello[1] = 'B'; hello[2] = '6'; hello[3] = 'U';
            hello[4] = PKT_HELLO;
            std::memcpy(hello + 5, token, 8);
            std::memcpy(hello + kHeaderLen, token, 16);
            int64_t endUs = now_us() + 3500000LL;
            while (running.load() && !peerConnected.load() && !g_stop.load() && now_us() < endUs) {
                for (const auto& dst : punchTargets) {
                    send_raw_to(hello, sizeof(hello), dst);
                }
                Sleep(100);
            }
        });

        rxThread = std::thread([this]() {
            uint8_t rawBuf[4096];
            int64_t lastRxUs = now_us();
            int64_t lastTurnRefreshUs = lastRxUs;
            while (running.load() && !g_stop.load()) {
                int64_t nowU = now_us();
                if (nowU - lastRxUs > 12000000LL) {
                    if (peerConnected.exchange(false)) {
                        emit_json("{\"type\":\"udp_closed\",\"reason\":\"timeout\"}");
                    }
                    break;
                }
                if (turnActive && (nowU - lastTurnRefreshUs) > 240000000LL) {
                    lastTurnRefreshUs = nowU;
                    send_turn_refresh(600);
                    sockaddr_in tp{};
                    bool hasTp = false;
                    {
                        std::lock_guard<std::mutex> lk(mtx);
                        hasTp = turnHasPeer;
                        tp = turnPeerAddr;
                    }
                    if (hasTp) send_turn_channel_bind(tp);
                }
                sockaddr_in from{};
                int flen = sizeof(from);
                int n = recvfrom(sock, reinterpret_cast<char*>(rawBuf), sizeof(rawBuf), 0,
                                 reinterpret_cast<sockaddr*>(&from), &flen);
                if (n <= 0) continue;

                const uint8_t* buf = rawBuf;
                bool fromTurn = false;
                sockaddr_in turnFromPeer{};
                bool hasTurnFromPeer = false;

                // RFC 5766 §11.4 Demultiplexing: ChannelData (0x40..0x7F) or STUN/TURN (cookie 0x2112A442)
                if (turnActive && n >= 4 && (rawBuf[0] & 0xC0) == 0x40) {
                    uint16_t ch = (uint16_t)((rawBuf[0] << 8) | rawBuf[1]);
                    int dlen = (rawBuf[2] << 8) | rawBuf[3];
                    if (ch != kTurnChannel || 4 + dlen > n) continue;
                    buf = rawBuf + 4;
                    n = dlen;
                    fromTurn = true;
                } else if (turnActive && n >= 20 && (rawBuf[0] & 0xC0) == 0x00 &&
                           rawBuf[4] == 0x21 && rawBuf[5] == 0x12 && rawBuf[6] == 0xA4 && rawBuf[7] == 0x42) {
                    uint16_t mtype = (uint16_t)((rawBuf[0] << 8) | rawBuf[1]);
                    int mlen = (rawBuf[2] << 8) | rawBuf[3];
                    int end = std::min(n, 20 + mlen);
                    if (mtype == 0x0109) {
                        turnChannelBound.store(true);
                        continue;
                    }
                    if (mtype == 0x0114 || mtype == 0x0118 || mtype == 0x0119) {
                        // 438 Stale Nonce -> capture fresh NONCE for next refresh/bind
                        int pos = 20;
                        while (pos + 4 <= end) {
                            uint16_t atype = (uint16_t)((rawBuf[pos] << 8) | rawBuf[pos + 1]);
                            int alen = (rawBuf[pos + 2] << 8) | rawBuf[pos + 3];
                            pos += 4;
                            if (pos + alen > end) break;
                            if (atype == 0x0015) {
                                std::lock_guard<std::mutex> lk(mtx);
                                turnNonce.assign(reinterpret_cast<const char*>(rawBuf + pos), (size_t)alen);
                            }
                            pos += (alen + 3) & ~3;
                        }
                        continue;
                    }
                    if (mtype != 0x0017) continue; // Only unwrap Data Indication (0x0017)
                    const uint8_t* innerPtr = nullptr;
                    int innerLen = 0;
                    int pos = 20;
                    while (pos + 4 <= end) {
                        uint16_t atype = (uint16_t)((rawBuf[pos] << 8) | rawBuf[pos + 1]);
                        int alen = (rawBuf[pos + 2] << 8) | rawBuf[pos + 3];
                        pos += 4;
                        if (pos + alen > end) break;
                        if (atype == 0x0012) {
                            if (stun_parse_xor_addr(rawBuf + pos, alen, turnFromPeer)) hasTurnFromPeer = true;
                        } else if (atype == 0x0013) {
                            innerPtr = rawBuf + pos;
                            innerLen = alen;
                        }
                        pos += (alen + 3) & ~3;
                    }
                    if (!innerPtr || innerLen < (int)kHeaderLen) continue;
                    buf = innerPtr;
                    n = innerLen;
                    fromTurn = true;
                }

                if (n < (int)kHeaderLen) continue;
                if (buf[0] != 'F' || buf[1] != 'B' || buf[2] != '6' || buf[3] != 'U') continue;
                if (!ct_eq(buf + 5, token, 8)) continue;
                lastRxUs = nowU;
                uint8_t ptype = buf[4];

                if (fromTurn) {
                    peerViaTurn.store(true);
                    if (hasTurnFromPeer) {
                        bool needBind = false;
                        {
                            std::lock_guard<std::mutex> lk(mtx);
                            if (!turnHasPeer || turnPeerAddr.sin_addr.s_addr != turnFromPeer.sin_addr.s_addr ||
                                turnPeerAddr.sin_port != turnFromPeer.sin_port || !turnChannelBound.load()) {
                                turnPeerAddr = turnFromPeer;
                                turnHasPeer = true;
                                needBind = true;
                            }
                        }
                        if (needBind) send_turn_channel_bind(turnFromPeer);
                    }
                } else {
                    peerViaTurn.store(false);
                }

                if (ptype == PKT_HELLO) {
                    if (n >= (int)(kHeaderLen + 16) && ct_eq(buf + kHeaderLen, token, 16)) {
                        bool firstConnect = false;
                        {
                            std::lock_guard<std::mutex> lk(mtx);
                            if (!fromTurn) peerAddr = from;
                            if (!peerConnected.exchange(true)) firstConnect = true;
                        }
                        std::vector<uint8_t> ack(kHeaderLen + 16 + streamInfoJson.size());
                        ack[0] = 'F'; ack[1] = 'B'; ack[2] = '6'; ack[3] = 'U';
                        ack[4] = PKT_HELLO_ACK;
                        std::memcpy(ack.data() + 5, token, 8);
                        std::memcpy(ack.data() + kHeaderLen, token, 16);
                        if (!streamInfoJson.empty()) {
                            std::memcpy(ack.data() + kHeaderLen + 16, streamInfoJson.data(), streamInfoJson.size());
                        }
                        send_peer_packet(ack.data(), ack.size(), from);
                        if (firstConnect) {
                            g_idr_req_us.store(now_us());
                            g_force_idr.store(true);
                            notify_pipeline_wake();
                            const sockaddr_in& dispAddr = (fromTurn && hasTurnFromPeer) ? turnFromPeer : from;
                            char ipb[32]{};
                            inet_ntop(AF_INET, &dispAddr.sin_addr, ipb, sizeof(ipb));
                            emit_json(std::string("{\"type\":\"udp_peer\",\"ip\":\"") + ipb +
                                      "\",\"port\":" + std::to_string(ntohs(dispAddr.sin_port)) +
                                      ",\"via_turn\":" + (fromTurn ? "true" : "false") + "}");
                        }
                    }
                } else if (ptype == PKT_BYE) {
                    if (peerConnected.exchange(false)) {
                        emit_json("{\"type\":\"udp_closed\",\"reason\":\"bye\"}");
                    }
                    break;
                } else if (ptype == PKT_NACK_KF) {
                    // Instant C++ NACK -> Hardware IDR with 0 Python round-trip!
                    g_idr_req_us.store(now_us());
                    g_force_idr.store(true);
                    notify_pipeline_wake();
                } else if (ptype == PKT_CONTROL && n >= (int)(kHeaderLen + 5)) {
                    if (!fromTurn) {
                        std::lock_guard<std::mutex> lk(mtx);
                        peerAddr = from;
                    }
                    uint32_t cseq = ((uint32_t)buf[13] << 24) | ((uint32_t)buf[14] << 16)
                                  | ((uint32_t)buf[15] << 8) | ((uint32_t)buf[16]);
                    std::string body(reinterpret_cast<const char*>(buf + 17), (size_t)(n - 17));
                    if (body.find("\"room_ping\"") != std::string::npos) {
                        // Ultra-low-latency <0.1ms native C++ clock-sync pong!
                        // Parse as double via strtod so Java JSONObject scientific notation (e.g. 1.9768E7) never truncates to 1.
                        double tClient = 0.0;
                        auto tp = body.find("\"t\"");
                        if (tp != std::string::npos) {
                            auto tc = body.find(':', tp);
                            if (tc != std::string::npos) tClient = std::strtod(body.c_str() + tc + 1, nullptr);
                        }
                        uint64_t monoMs = (uint64_t)GetTickCount64();
                        char pong[192];
                        std::snprintf(pong, sizeof(pong),
                            "{\"type\":\"room_pong\",\"t\":%.3f,\"t1\":%llu,\"t2\":%llu}",
                            tClient, (unsigned long long)monoMs, (unsigned long long)monoMs);
                        send_control_reply_json(pong);
                    } else {
                        emit_json(std::string("{\"type\":\"udp_ctrl\",\"seq\":") + std::to_string(cseq) +
                                  ",\"b64\":\"" + base64_encode(buf + 17, (size_t)(n - 17)) + "\"}");
                    }
                }
            }
            running.store(false);
            peerConnected.store(false);
        });
        return true;
    }

    // Native C++ 64-bit XOR-FEC + Byte-Paced UDP AU Delivery (Zero Python in Video Hot Path!)
    bool send_au(const uint8_t* au, size_t auLen, bool isKey, uint32_t ptsMs) {
        if (!peerConnected.load() || !au || auLen == 0) return false;
        size_t chunkCnt = (auLen + kMaxChunkData - 1) / kMaxChunkData;
        if (chunkCnt == 0 || chunkCnt > 250) {
            // Oversize AU -> notify client & trigger clean IDR
            char ovf[96];
            std::snprintf(ovf, sizeof(ovf), "{\"type\":\"udp_oversize\",\"frame_id\":%u,\"bytes\":%zu}",
                          frameId + 1, auLen);
            send_control_reply_json(ovf);
            g_force_idr.store(true);
            return true;
        }
        sockaddr_in dst{};
        {
            std::lock_guard<std::mutex> lk(mtx);
            dst = peerAddr;
        }
        uint32_t fid = ++frameId;
        uint8_t flags = isKey ? 1 : 0;
        const int cfgPaceKbps = g_udp_pacing_kbps.load();
        const double paceBps = (cfgPaceKbps >= 1500)
            ? ((double)cfgPaceKbps * 1000.0)
            : (isLan ? 16000000.0 : 8000000.0);
        const double bytesPerSec = paceBps / 8.0;
        const int64_t t0 = now_us();
        const int64_t maxPaceDeadlineUs = t0 + (isKey ? 10000LL : 6000LL);
        size_t bytesPaced = 0;

        auto pace_wait = [&](size_t sentBytes) {
            bytesPaced += sentBytes;
            if (chunkCnt <= 4) return;
            double wantUs = ((double)bytesPaced / bytesPerSec) * 1000000.0;
            int64_t nowU = now_us();
            if (nowU >= maxPaceDeadlineUs) return;
            double remUs = wantUs - (double)(nowU - t0);
            if (remUs >= 1200.0) {
                DWORD ms = (DWORD)std::min(2.0, (remUs - 300.0) / 1000.0);
                if (ms > 0) Sleep(ms);
            } else if (remUs >= 120.0) {
                int64_t targetU = std::min(maxPaceDeadlineUs, t0 + (int64_t)wantUs);
                while (now_us() < targetU) {
                    SwitchToThread();
                }
            }
        };

        uint8_t dgram[kHeaderLen + 14 + kMaxChunkData];
        dgram[0] = 'F'; dgram[1] = 'B'; dgram[2] = '6'; dgram[3] = 'U';
        std::memcpy(dgram + 5, token, 8);

        for (size_t idx = 0; idx < chunkCnt; ++idx) {
            size_t off = idx * kMaxChunkData;
            size_t partLen = std::min(kMaxChunkData, auLen - off);
            dgram[4] = PKT_VIDEO_CHUNK;
            dgram[13] = (uint8_t)((fid >> 24) & 0xFF);
            dgram[14] = (uint8_t)((fid >> 16) & 0xFF);
            dgram[15] = (uint8_t)((fid >> 8) & 0xFF);
            dgram[16] = (uint8_t)(fid & 0xFF);
            dgram[17] = (uint8_t)idx;
            dgram[18] = (uint8_t)chunkCnt;
            dgram[19] = flags;
            dgram[20] = (uint8_t)((ptsMs >> 24) & 0xFF);
            dgram[21] = (uint8_t)((ptsMs >> 16) & 0xFF);
            dgram[22] = (uint8_t)((ptsMs >> 8) & 0xFF);
            dgram[23] = (uint8_t)(ptsMs & 0xFF);
            std::memcpy(dgram + 24, au + off, partLen);
            size_t pktLen = 24 + partLen;
            send_peer_packet(dgram, pktLen, dst);
            ++udpPacketsSent;
            pace_wait(pktLen);
        }

        // Adaptive 64-bit word-aligned XOR Parity FEC (0=off on spotless LAN, 2..8 driven by receiver loss!)
        int cfgFec = g_fec_group_size.load();
        if (cfgFec > 0 && chunkCnt >= 2) {
            size_t gsize = (isKey && chunkCnt >= 4 && cfgFec > 3) ? 3 : (size_t)cfgFec;
            alignas(8) uint8_t parity[kMaxChunkData];
            for (size_t gStart = 0; gStart < chunkCnt; gStart += gsize) {
                size_t gLen = std::min(gsize, chunkCnt - gStart);
                if (gLen < 2) continue;
                size_t maxLen = 0;
                for (size_t k = 0; k < gLen; ++k) {
                    size_t off = (gStart + k) * kMaxChunkData;
                    size_t pl = std::min(kMaxChunkData, auLen - off);
                    if (pl > maxLen) maxLen = pl;
                }
                std::memset(parity, 0, maxLen);
                uint16_t lenXor = 0;
                for (size_t k = 0; k < gLen; ++k) {
                    size_t off = (gStart + k) * kMaxChunkData;
                    size_t pl = std::min(kMaxChunkData, auLen - off);
                    lenXor ^= (uint16_t)pl;
                    const uint8_t* src = au + off;
                    size_t i = 0;
                    for (; i + 8 <= pl; i += 8) {
                        uint64_t a, b;
                        std::memcpy(&a, parity + i, 8);
                        std::memcpy(&b, src + i, 8);
                        a ^= b;
                        std::memcpy(parity + i, &a, 8);
                    }
                    for (; i < pl; ++i) parity[i] ^= src[i];
                }
                dgram[4] = PKT_FEC_PARITY;
                dgram[13] = (uint8_t)((fid >> 24) & 0xFF);
                dgram[14] = (uint8_t)((fid >> 16) & 0xFF);
                dgram[15] = (uint8_t)((fid >> 8) & 0xFF);
                dgram[16] = (uint8_t)(fid & 0xFF);
                dgram[17] = (uint8_t)gStart;
                dgram[18] = (uint8_t)gLen;
                dgram[19] = flags;
                dgram[20] = (uint8_t)((ptsMs >> 24) & 0xFF);
                dgram[21] = (uint8_t)((ptsMs >> 16) & 0xFF);
                dgram[22] = (uint8_t)((ptsMs >> 8) & 0xFF);
                dgram[23] = (uint8_t)(ptsMs & 0xFF);
                dgram[24] = (uint8_t)((lenXor >> 8) & 0xFF);
                dgram[25] = (uint8_t)(lenXor & 0xFF);
                dgram[26] = (uint8_t)chunkCnt;
                std::memcpy(dgram + 27, parity, maxLen);
                size_t fecLen = 27 + maxLen;
                send_peer_packet(dgram, fecLen, dst);
                ++udpPacketsSent;
                pace_wait(fecLen);
            }
        }
        return true;
    }
};

static NativeUdpTransport g_udp;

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
        if (line.find("\"udp_start\"") != std::string::npos) {
            std::string tok = json_get_str(line, "token");
            int port = json_get_int(line, "port", 0);
            int lan = json_get_int(line, "lan", 1);
            std::string peers = json_get_str(line, "peers");
            std::string infoB64 = json_get_str(line, "info_b64");
            std::string bindIp = json_get_str(line, "bind_ip");
            std::string turnHost = json_get_str(line, "turn_host");
            int turnPort = json_get_int(line, "turn_port", 0);
            std::string turnUser = json_get_str(line, "turn_user");
            std::string turnPass = json_get_str(line, "turn_pass");
            std::string permIps = json_get_str(line, "perm_ips");
            g_udp.start(tok, port, lan != 0, peers, base64_decode(infoB64), bindIp,
                        turnHost, turnPort, turnUser, turnPass, permIps);
        } else if (line.find("\"udp_stop\"") != std::string::npos) {
            g_udp.stop();
        } else if (line.find("\"udp_reply\"") != std::string::npos) {
            std::string b64 = json_get_str(line, "b64");
            if (!b64.empty()) g_udp.send_control_reply_json(base64_decode(b64));
        } else if (line.find("\"fec\"") != std::string::npos) {
            int g = json_get_int(line, "group", 4);
            if (g == 0 || (g >= 2 && g <= 8)) {
                g_fec_group_size.store(g);
            }
        } else if (line.find("\"pace\"") != std::string::npos) {
            int pk = json_get_int(line, "pace_kbps", 0);
            if (pk == 0 || (pk >= 1500 && pk <= 60000)) {
                g_udp_pacing_kbps.store(pk);
            }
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
    WSADATA wsa{};
    WSAStartup(MAKEWORD(2, 2), &wsa);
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
        "\",\"pipeline\":\"async_4stage_native_udp\",\"nvenc_async\":" + (enc.asyncMode ? "true" : "false") +
        ",\"native_udp\":true,\"codec\":\"" + (isHevc ? "hevc" : "h264") +
        "\",\"adapter\":\"" + json_escape(nvName) +
        "\",\"cap_adapter\":\"" + json_escape(capAdapterLabel) +
        "\",\"capture_kind\":\"" + (useWgcWin ? "wgc_window" : "dxgi_monitor") +
        "\",\"zero_copy\":" + (isZeroCopy ? "true" : "false") +
        ",\"width\":" + std::to_string(width) +
        ",\"height\":" + std::to_string(height) +
        ",\"fps\":" + std::to_string(fps) + "}"
    );

    // =========================================================================
    // FarmBot v7 4-Stage Truly Asynchronous Native GPU + Network Pipeline:
    //   Stage 1 (capThread):   DXGI/WGC -> 5-Slot Latest-Frame GPU Ring Buffer
    //   Stage 2a (submit loop):Non-blocking NVENC Submit (enableEncodeAsync=1)
    //   Stage 2b (lockThread): Overlapped Win32 Event Wait + Bitstream Lock
    //   Stage 3 (netThread):   Native Winsock2 UDP + 64-bit XOR-FEC (0 Python!)
    // =========================================================================
    struct RawFrameMeta {
        bool valid = false;
        bool isFresh = false;
        int64_t capUs = 0;
        uint32_t ptsMs = 0;
    };
    struct InFlightJob {
        int slot = -1;
        int ticket = -1;
        NV_ENC_INPUT_PTR mapped = nullptr;
        RawFrameMeta meta{};
        int64_t submitUs = 0;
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
    bool slotInFlight[NvencSession::kRingSize]{};
    RawFrameMeta slotMeta[NvencSession::kRingSize];

    std::mutex asyncMtx;
    std::condition_variable asyncCv;
    bool ticketInUse[NvencSession::kAsyncDepth]{};
    std::deque<InFlightJob> inFlightQueue;

    static constexpr size_t kMaxOutQueue = 4;
    std::mutex outMtx;
    std::condition_variable outCv;
    std::deque<EncodedAuPacket> outQueue;

    // Reusable Packet Memory Pool (zero per-frame heap malloc/free spikes on hot video path!)
    static constexpr size_t kBufPoolMax = 8;
    std::mutex poolMtx;
    std::vector<std::vector<uint8_t>> auBufPool;
    auBufPool.reserve(kBufPoolMax);
    for (size_t i = 0; i < 6; ++i) {
        std::vector<uint8_t> b;
        b.reserve(262144);
        auBufPool.push_back(std::move(b));
    }
    auto acquire_au_buf = [&]() -> std::vector<uint8_t> {
        std::lock_guard<std::mutex> lk(poolMtx);
        if (!auBufPool.empty()) {
            std::vector<uint8_t> b = std::move(auBufPool.back());
            auBufPool.pop_back();
            b.clear();
            return b;
        }
        std::vector<uint8_t> b;
        b.reserve(262144);
        return b;
    };
    auto release_au_buf = [&](std::vector<uint8_t>&& b) {
        if (b.capacity() > 4 * 1024 * 1024) return;
        b.clear();
        std::lock_guard<std::mutex> lk(poolMtx);
        if (auBufPool.size() < kBufPoolMax) {
            auBufPool.push_back(std::move(b));
        }
    };

    std::mutex statMtx;
    int statFresh = 0, statRep = 0, statCapCnt = 0, statRawDropped = 0, statPresentSync = 0;
    double statCapSumMs = 0.0, statCapMaxMs = 0.0;
    int statEnc = 0, statEncFails = 0, statOutDropped = 0;
    double statEncSumMs = 0.0, statEncMaxMs = 0.0, lastIdrMs = 0.0;
    std::string statLastEncErr;
    std::atomic<bool> curZeroCopy{isZeroCopy};
    std::atomic<int> gEncEwmaX10{60};  // Rolling NVENC encode latency (ms * 10) for GPU-pressure repeat throttling

    g_raw_cv_ptr = &rawCv;
    g_async_cv_ptr = &asyncCv;
    g_out_cv_ptr = &outCv;

    std::thread ctrlThread(stdin_control_thread);

    const int64_t tStartUs = now_us();
    const int64_t periodUs = 1000000LL / (fps > 0 ? fps : 60);

    // Stage 3: Native C++ Network Sender Thread (Winsock2 UDP + 64-bit XOR-FEC, or stdout WS fallback)
    // Smooths output spacing when small repeat frames finish NVENC faster than large fresh frames,
    // preventing 3ms/30ms frame bunching without adding latency to keyframes or queued bursts!
    std::thread netThread([&]() {
        HANDLE netTimer = CreateWaitableTimerExW(nullptr, nullptr, 0x00000002 /* CREATE_WAITABLE_TIMER_HIGH_RESOLUTION */, TIMER_ALL_ACCESS);
        if (!netTimer) netTimer = CreateWaitableTimerW(nullptr, TRUE, nullptr);
        int64_t lastSendStartUs = 0;
        while (true) {
            EncodedAuPacket pkt;
            bool queueEmptyAfter = true;
            {
                std::unique_lock<std::mutex> lk(outMtx);
                outCv.wait(lk, [&]() { return !outQueue.empty() || g_stop.load(); });
                if (g_stop.load()) break;
                pkt = std::move(outQueue.front());
                outQueue.pop_front();
                queueEmptyAfter = outQueue.empty();
            }
            bool pktFresh = ((pkt.flags & 2) != 0);
            if (!pkt.isKey && queueEmptyAfter && lastSendStartUs > 0) {
                // Hold tiny fast-encoded repeat frames (and ultra-early frames) so wire spacing stays ~16.7ms
                int64_t minGapUs = pktFresh ? (periodUs - 4500LL) : (periodUs - 1500LL);
                int64_t elapsedUs = now_us() - lastSendStartUs;
                int64_t holdUs = minGapUs - elapsedUs;
                if (holdUs > 1000LL && holdUs <= 13000LL) {
                    if (netTimer) {
                        LARGE_INTEGER due{};
                        due.QuadPart = -holdUs * 10LL;
                        if (SetWaitableTimer(netTimer, &due, 0, nullptr, nullptr, FALSE)) {
                            WaitForSingleObject(netTimer, 20);
                        }
                    } else {
                        Sleep((DWORD)(holdUs / 1000));
                    }
                }
            }
            lastSendStartUs = now_us();
            if (g_udp.peerConnected.load()) {
                // Complete Native C++ Video Delivery: 0 bytes cross Python stdout pipe!
                g_udp.send_au(pkt.data.data(), pkt.data.size(), pkt.isKey, pkt.ptsMs);
            } else {
                if (!write_au_packet(pkt.data.data(), (uint32_t)pkt.data.size(), pkt.flags, pkt.ptsMs, pkt.cap10, pkt.enc10)) {
                    release_au_buf(std::move(pkt.data));
                    g_stop.store(true);
                    notify_pipeline_wake();
                    break;
                }
            }
            release_au_buf(std::move(pkt.data));
        }
        if (netTimer) CloseHandle(netTimer);
    });

    // Stage 2b: Dedicated Overlapped NVENC Completion & Bitstream Lock Thread
    std::thread lockThread([&]() {
        int consecLockFails = 0;
        while (true) {
            InFlightJob job{};
            {
                std::unique_lock<std::mutex> lk(asyncMtx);
                asyncCv.wait(lk, [&]() { return !inFlightQueue.empty() || g_stop.load(); });
                if (inFlightQueue.empty() && g_stop.load()) break;
                job = inFlightQueue.front();
                inFlightQueue.pop_front();
            }

            std::vector<uint8_t> auBuf = acquire_au_buf();
            bool outKey = false;
            std::string lerr;
            bool okLock = enc.finish_slot(job.ticket, job.mapped, auBuf, outKey, lerr);
            int64_t te1 = now_us();

            {
                std::lock_guard<std::mutex> rlk(rawMtx);
                if (job.slot >= 0 && job.slot < NvencSession::kRingSize) {
                    slotInFlight[job.slot] = false;
                }
            }
            {
                std::lock_guard<std::mutex> alk(asyncMtx);
                if (job.ticket >= 0 && job.ticket < NvencSession::kAsyncDepth) {
                    ticketInUse[job.ticket] = false;
                }
            }
            asyncCv.notify_all();
            rawCv.notify_one();

            if (okLock) {
                consecLockFails = 0;
                double encMs = (double)(te1 - job.submitUs) / 1000.0;
                int prevEwma = gEncEwmaX10.load(std::memory_order_relaxed);
                int curX10 = (int)std::min(5000.0, std::max(0.0, encMs * 10.0));
                gEncEwmaX10.store((prevEwma * 3 + curX10) / 4, std::memory_order_relaxed);
                {
                    std::lock_guard<std::mutex> slk(statMtx);
                    ++statEnc;
                    statEncSumMs += encMs;
                    if (encMs > statEncMaxMs) statEncMaxMs = encMs;
                    if (outKey) {
                        int64_t reqUs = g_idr_req_us.exchange(0);
                        if (reqUs > 0 && te1 > reqUs) {
                            lastIdrMs = (double)(te1 - reqUs) / 1000.0;
                        }
                    }
                }
                EncodedAuPacket pkt;
                pkt.data = std::move(auBuf);
                pkt.flags = (uint8_t)((outKey ? 1 : 0) | (job.meta.isFresh ? 2 : 0));
                pkt.ptsMs = job.meta.ptsMs;
                pkt.cap10 = (uint16_t)std::min<int64_t>(65535, job.meta.capUs / 10);
                pkt.enc10 = (uint16_t)std::min<int64_t>(65535, (te1 - job.submitUs) / 10);
                pkt.isKey = outKey;

                int droppedOutNow = 0;
                {
                    std::lock_guard<std::mutex> olk(outMtx);
                    if (outQueue.size() >= kMaxOutQueue) {
                        if (outKey) {
                            droppedOutNow = (int)outQueue.size();
                            while (!outQueue.empty()) {
                                release_au_buf(std::move(outQueue.front().data));
                                outQueue.pop_front();
                            }
                            outQueue.push_back(std::move(pkt));
                        } else {
                            droppedOutNow = (int)outQueue.size() + 1;
                            while (!outQueue.empty()) {
                                release_au_buf(std::move(outQueue.front().data));
                                outQueue.pop_front();
                            }
                            release_au_buf(std::move(pkt.data));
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
                release_au_buf(std::move(auBuf));
                ++consecLockFails;
                {
                    std::lock_guard<std::mutex> slk(statMtx);
                    ++statEncFails;
                    if (!lerr.empty()) statLastEncErr = lerr;
                }
                if (consecLockFails >= 30) {
                    emit_error(std::string("NVENC async lock failed 30 consecutive frames: ") + (lerr.empty() ? "unknown" : lerr));
                    g_stop.store(true);
                    notify_pipeline_wake();
                    break;
                }
            }
        }
    });

    // Stage 1: Presentation-Synchronized DXGI/WGC Capture Thread -> 5-Slot Latest-Frame GPU Ring
    // Strictly caps output <= targetFps (prevents 65-74 FPS over-production on 60 Hz displays)
    // and suppresses unnecessary duplicate-frame encodes when the game hasn't presented new pixels.
    std::thread capThread([&]() {
        HANDLE paceTimer = CreateWaitableTimerExW(nullptr, nullptr, 0x00000002 /* CREATE_WAITABLE_TIMER_HIGH_RESOLUTION */, TIMER_ALL_ACCESS);
        if (!paceTimer) paceTimer = CreateWaitableTimerW(nullptr, TRUE, nullptr);
        auto sleep_us = [&](int64_t us) {
            if (us <= 800) return;
            if (paceTimer) {
                LARGE_INTEGER due{};
                due.QuadPart = -us * 10LL;
                if (SetWaitableTimer(paceTimer, &due, 0, nullptr, nullptr, FALSE)) {
                    WaitForSingleObject(paceTimer, 50);
                    return;
                }
            }
            Sleep((DWORD)(us / 1000));
        };
        int64_t lastEmitUs = 0;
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
                    if (!slotInFlight[cand] && cand != latestSlot) {
                        writeSlot = cand;
                        break;
                    }
                }
            }
            if (writeSlot < 0) {
                Sleep(1);
                continue;
            }

            // 1. Drift-free 60.000 Hz metronome: absorb wait inside DXGI AcquireNextFrame up to nextTickUs,
            //    never emitting faster than targetFps (strictly <= 60.0 Hz, zero 68-74 FPS catch-up bursts!).
            int64_t nowBefore = now_us();
            if (!firstCap && !g_force_idr.load()) {
                int64_t waitBeforeCapUs = (nextTickUs - nowBefore) - 12000LL;
                if (waitBeforeCapUs > 1000LL) {
                    sleep_us(waitBeforeCapUs);
                    if (g_stop.load()) break;
                    nowBefore = now_us();
                }
            }
            int64_t remUs = nextTickUs - nowBefore;
            UINT dxgiTimeoutMs = firstCap
                ? 100U
                : (UINT)std::max<int64_t>(1, std::min<int64_t>(14, remUs / 1000LL));
            int64_t presentUs = 0;

            int64_t copyUs = 0;
            int64_t tc0 = now_us();
            int grabRes = useWgcWin
                ? wgcCap.grab_to_rtx(rtxDev.Get(), rtxCtx.Get(), scaler, enc.ringTex[writeSlot].Get(), width, height)
                : cap.grab_to_rtx(rtxDev.Get(), rtxCtx.Get(), scaler, enc.ringTex[writeSlot].Get(), width, height, dxgiTimeoutMs, &presentUs, /*copyOnRepeat=*/false, &copyUs);
            int64_t tc1 = now_us();

            if (grabRes < 0) {
                ++reattachFails;
                if (reattachFails > 15) {
                    emit_error(useWgcWin ? "WGC game window closed or lost" : "DXGI capture lost permanently");
                    g_stop.store(true);
                    notify_pipeline_wake();
                    break;
                }
                Sleep(50);
                if (!useWgcWin && cap.attach(rtxDev.Get(), rtxCtx.Get(), nvDesc.AdapterLuid, targetDevName)) {
                    reattachFails = 0;
                    curZeroCopy.store(cap.sameAdapter);
                }
                nextTickUs = now_us();
                continue;
            }
            reattachFails = 0;
            bool hasValid = useWgcWin ? wgcCap.hasValidFrame : cap.hasValidFrame;
            if (!hasValid) {
                Sleep(2);
                continue;
            }

            // Pace fresh frame cleanly to nextTickUs if it arrived early (eliminates 16/32ms alternating jitter & >60 FPS bursts!)
            int64_t remAfterUs = nextTickUs - tc1;
            if (!firstCap && !g_force_idr.load() && remAfterUs > 1000LL && remAfterUs < periodUs) {
                sleep_us(remAfterUs);
                if (g_stop.load()) break;
                tc1 = now_us();
            }

            bool wasFirstCap = firstCap;
            firstCap = false;
            bool isFresh = (grabRes == 1);

            // Advance drift-free metronome; clamp if behind so we NEVER fire catch-up bursts > targetFps!
            nextTickUs += periodUs;
            if (nextTickUs < tc1) {
                nextTickUs = tc1 + periodUs;
            }

            // 2. GPU-pressure repeat throttle: emit dead-steady 60.0 Hz when NVENC is healthy (enc_ms < 18ms),
            //    and automatically skip alternate duplicate frames (34ms = ~29 FPS floor) ONLY during heavy GPU spikes!
            double encEwmaMs = gEncEwmaX10.load(std::memory_order_relaxed) / 10.0;
            int64_t repeatGapUs = (encEwmaMs >= 18.0) ? 34000LL : (periodUs - 2000LL);
            bool emitRepeat = wasFirstCap || (lastEmitUs == 0) || ((tc1 - lastEmitUs) >= repeatGapUs) || g_force_idr.load();
            if (!isFresh && !emitRepeat) {
                continue;
            }
            if (!isFresh && !useWgcWin) {
                int64_t tr0 = now_us();
                cap.copy_last_to_rtx(rtxDev.Get(), rtxCtx.Get(), scaler, enc.ringTex[writeSlot].Get(), width, height);
                copyUs = std::max<int64_t>(0, now_us() - tr0);
            }

            int64_t tf0 = now_us();
            rtxCtx->Flush();
            int64_t flushUs = std::max<int64_t>(0, now_us() - tf0);
            int64_t realCapUs = useWgcWin ? std::max<int64_t>(0, tc1 - tc0) : (copyUs + flushUs);
            lastCapSlot = writeSlot;
            lastEmitUs = tc1;

            bool presentSynced = (isFresh && presentUs > 0 && std::abs(tc1 - presentUs) < periodUs * 2);
            double capMs = (double)realCapUs / 1000.0;
            uint32_t ptsMs = (uint32_t)((tc1 - tStartUs) / 1000LL);
            if (ptsMs <= lastPtsMs && lastPtsMs > 0) ptsMs = lastPtsMs + 1;
            lastPtsMs = ptsMs;

            int droppedNow = 0;
            {
                std::lock_guard<std::mutex> lk(rawMtx);
                if (latestSlot != -1) {
                    droppedNow = 1;
                }
                slotMeta[writeSlot].valid = true;
                slotMeta[writeSlot].isFresh = isFresh;
                slotMeta[writeSlot].capUs = realCapUs;
                slotMeta[writeSlot].ptsMs = ptsMs;
                latestSlot = writeSlot;
            }
            {
                std::lock_guard<std::mutex> slk(statMtx);
                if (isFresh) ++statFresh; else ++statRep;
                if (presentSynced) ++statPresentSync;
                ++statCapCnt;
                statCapSumMs += capMs;
                if (capMs > statCapMaxMs) statCapMaxMs = capMs;
                statRawDropped += droppedNow;
            }
            rawCv.notify_one();
        }
        if (paceTimer) CloseHandle(paceTimer);
    });

    // Stage 2a: Non-Blocking NVENC Hardware Submit Loop
    int consecEncodeFails = 0;
    bool firstFrame = true;
    int64_t statStartUs = tStartUs;
    uint64_t prevUdpPkts = 0;
    uint64_t statsSeq = 0;

    while (!g_stop.load()) {
        int reqKbps = g_pending_bitrate.exchange(0);
        if (reqKbps > 0) {
            // Drain any in-flight async frames briefly before nvEncReconfigureEncoder
            std::unique_lock<std::mutex> alk(asyncMtx);
            asyncCv.wait_for(alk, std::chrono::milliseconds(120), [&]() {
                bool anyBusy = false;
                for (int i = 0; i < NvencSession::kAsyncDepth; ++i) if (ticketInUse[i]) anyBusy = true;
                return (!anyBusy && inFlightQueue.empty()) || g_stop.load();
            });
            if (!g_stop.load()) {
                enc.reconfigure_bitrate(reqKbps, isLan);
            }
        }

        // Acquire a free async ticket (non-blocking whenever < kAsyncDepth frames in flight)
        int ticket = -1;
        {
            std::unique_lock<std::mutex> alk(asyncMtx);
            asyncCv.wait_for(alk, std::chrono::milliseconds(25), [&]() {
                for (int i = 0; i < NvencSession::kAsyncDepth; ++i) if (!ticketInUse[i]) return true;
                return g_stop.load();
            });
            if (g_stop.load()) break;
            for (int i = 0; i < NvencSession::kAsyncDepth; ++i) {
                if (!ticketInUse[i]) { ticket = i; break; }
            }
        }

        if (ticket >= 0) {
            int encSlot = -1;
            RawFrameMeta meta{};
            {
                std::unique_lock<std::mutex> lk(rawMtx);
                rawCv.wait_for(lk, std::chrono::milliseconds(40), [&]() {
                    return latestSlot != -1 || g_stop.load() || g_pending_bitrate.load() > 0;
                });
                if (g_stop.load()) break;
                if (latestSlot != -1) {
                    encSlot = latestSlot;
                    latestSlot = -1;
                    slotInFlight[encSlot] = true;
                    meta = slotMeta[encSlot];
                }
            }

            if (encSlot >= 0) {
                bool wantIdr = firstFrame || g_force_idr.exchange(false);
                firstFrame = false;

                int64_t ts0 = now_us();
                NV_ENC_INPUT_PTR mapped = nullptr;
                std::string serr;
                bool okSub = enc.submit_slot(encSlot, ticket, (uint64_t)meta.ptsMs * 1000ULL, wantIdr, mapped, serr);
                if (okSub) {
                    consecEncodeFails = 0;
                    {
                        std::lock_guard<std::mutex> alk(asyncMtx);
                        ticketInUse[ticket] = true;
                        inFlightQueue.push_back(InFlightJob{encSlot, ticket, mapped, meta, ts0});
                    }
                    asyncCv.notify_one();
                } else {
                    {
                        std::lock_guard<std::mutex> lk(rawMtx);
                        slotInFlight[encSlot] = false;
                    }
                    ++consecEncodeFails;
                    {
                        std::lock_guard<std::mutex> slk(statMtx);
                        ++statEncFails;
                        if (!serr.empty()) statLastEncErr = serr;
                    }
                    if (consecEncodeFails >= 30) {
                        emit_error(std::string("NVENC submit failed 30 consecutive frames: ") + (serr.empty() ? "unknown" : serr));
                        g_stop.store(true);
                        break;
                    }
                }
            }
        }

        int64_t now = now_us();
        if (now - statStartUs >= 1000000LL) {
            double dt = (double)(now - statStartUs) / 1000000.0;
            int snapFresh = 0, snapRep = 0, snapCapCnt = 0, snapRawDrop = 0, snapOutDrop = 0, snapPSync = 0;
            int snapEnc = 0, snapEncFails = 0;
            double snapCapSum = 0.0, snapCapMax = 0.0, snapEncSum = 0.0, snapEncMax = 0.0, snapIdrMs = 0.0;
            std::string snapErr;
            {
                std::lock_guard<std::mutex> slk(statMtx);
                snapFresh = statFresh; statFresh = 0;
                snapRep = statRep; statRep = 0;
                snapPSync = statPresentSync; statPresentSync = 0;
                snapCapCnt = statCapCnt; statCapCnt = 0;
                snapCapSum = statCapSumMs; statCapSumMs = 0.0;
                snapCapMax = statCapMaxMs; statCapMaxMs = 0.0;
                snapRawDrop = statRawDropped; statRawDropped = 0;
                snapOutDrop = statOutDropped; statOutDropped = 0;
                snapEnc = statEnc; statEnc = 0;
                snapEncFails = statEncFails; statEncFails = 0;
                snapEncSum = statEncSumMs; statEncSumMs = 0.0;
                snapEncMax = statEncMaxMs; statEncMaxMs = 0.0;
                snapIdrMs = lastIdrMs;
                snapErr = statLastEncErr; statLastEncErr.clear();
            }
            uint64_t curUdp = g_udp.udpPacketsSent.load();
            uint64_t udpDelta = curUdp - prevUdpPkts;
            prevUdpPkts = curUdp;
            double capAvgMs = snapCapCnt > 0 ? (snapCapSum / (double)snapCapCnt) : 0.0;
            double encAvgMs = snapEnc > 0 ? (snapEncSum / (double)snapEnc) : 0.0;
            ++statsSeq;
            char buf[960];
            std::snprintf(
                buf, sizeof(buf),
                "{\"type\":\"stats\",\"stats_seq\":%llu,\"pipeline\":\"async_4stage_native_udp\",\"nvenc_async\":%s,\"udp_active\":%s,"
                "\"udp_pkts\":%llu,\"fec_group\":%d,\"present_sync_fps\":%.1f,\"fresh_fps\":%.1f,\"rep_fps\":%.1f,\"enc_fps\":%.1f,"
                "\"cap_ms_avg\":%.2f,\"cap_ms_max\":%.2f,\"enc_ms_avg\":%.2f,\"enc_ms_max\":%.2f,"
                "\"raw_dropped\":%d,\"out_dropped\":%d,\"idr_req_to_out_ms\":%.2f,\"zero_copy\":%s,"
                "\"enc_fails\":%d,\"last_enc_err\":\"%s\"}",
                (unsigned long long)statsSeq,
                enc.asyncMode ? "true" : "false",
                g_udp.peerConnected.load() ? "true" : "false",
                (unsigned long long)udpDelta,
                g_fec_group_size.load(),
                snapPSync / dt,
                snapFresh / dt, snapRep / dt, snapEnc / dt,
                capAvgMs, snapCapMax, encAvgMs, snapEncMax,
                snapRawDrop, snapOutDrop, snapIdrMs,
                curZeroCopy.load() ? "true" : "false",
                snapEncFails,
                json_escape(snapErr).c_str()
            );
            emit_json(buf);
            statStartUs = now;
        }
    }

    g_stop.store(true);
    notify_pipeline_wake();
    g_udp.stop();
    if (capThread.joinable()) capThread.join();
    if (lockThread.joinable()) lockThread.join();
    if (netThread.joinable()) netThread.join();
    g_raw_cv_ptr = nullptr;
    g_async_cv_ptr = nullptr;
    g_out_cv_ptr = nullptr;
    enc.close();
    wgcCap.close();
    if (ctrlThread.joinable()) ctrlThread.detach();
    timeEndPeriod(1);
    WSACleanup();
    return 0;
}
