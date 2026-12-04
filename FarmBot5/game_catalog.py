"""Windows game shortcut resolver (.lnk/.url), 64x64 RGBA icon extractor, and PC game scanner.

Zero heavy dependencies: uses stdlib + Win32 ctypes + Pillow (optional fallback if absent).
"""
import configparser
import ctypes
import ctypes.wintypes as wt
import hashlib
import io
import json
import os
import re
from pathlib import Path

SKIP_NAME_PATTERNS = (
    'uninstall', 'uninst', 'setup', 'install', 'update', 'updater', 'crash', 'redist',
    'vcredist', 'directx', 'dxsetup', 'readme', 'manual', 'help', 'website', 'support',
    'chrome', 'brave', 'edge', 'firefox', 'notepad', 'calc', 'vscode', 'visual studio',
    'android studio', 'android-studio', 'antigravity', 'farmbot', 'ldplayer', 'ldmultiplayer',
    'calibre', 'gimp', 'proton vpn', 'proton mail', 'proton pass', 'protonpass',
    'nvidia app', 'logitech', 'fortect', 'oslink', 'discord', 'spotify', 'whatsapp', 'telegram',
    'obs studio', 'zoom', 'teams', 'slack', 'word', 'excel', 'powerpoint', 'onedrive', 'python',
    'pycharm', 'photoshop', 'wiztree', 'keil', 'emu8086', 'internet download manager', 'idman',
    'redragon', 'librehardwaremonitor', 'run_gui', 'stremio', 'mudfish', 'steamtools',
    'cosmic byte', 'overwolf', 'valorant tracker',
)


def _expand_win_path(raw):
    s = str(raw or '').strip().strip('"').strip()
    if not s:
        return ''
    return os.path.expandvars(s)


def _resolve_lnk_com(lnk_path):
    """Resolve Windows .lnk via WScript.Shell COM (fast, accurate target/args/workdir/icon)."""
    if os.name != 'nt':
        return None
    try:
        import comtypes
        import comtypes.client
        comtypes.CoInitialize()
        shell = comtypes.client.CreateObject('WScript.Shell')
        sc = shell.CreateShortCut(str(lnk_path))
        target = _expand_win_path(
            getattr(sc, 'TargetPath', '') or getattr(sc, 'Targetpath', '') or ''
        )
        args = str(getattr(sc, 'Arguments', '') or '').strip()
        workdir = _expand_win_path(getattr(sc, 'WorkingDirectory', '') or '')
        icon_raw = str(getattr(sc, 'IconLocation', '') or '').strip()
        icon_path, icon_idx = '', 0
        if icon_raw:
            parts = icon_raw.rsplit(',', 1)
            icon_path = _expand_win_path(parts[0])
            if len(parts) == 2:
                try:
                    icon_idx = int(parts[1].strip())
                except ValueError:
                    icon_idx = 0
        if not target and not icon_path:
            return None
        return {
            'target': target,
            'arguments': args,
            'working_dir': workdir,
            'icon_path': icon_path,
            'icon_index': icon_idx,
        }
    except Exception:
        return None


def _read_cstr(buf, off, encoding='mbcs'):
    if off <= 0 or off >= len(buf):
        return ''
    end = buf.find(b'\x00', off)
    if end < 0:
        end = len(buf)
    try:
        return buf[off:end].decode(encoding if os.name == 'nt' else 'latin1', errors='ignore')
    except Exception:
        return ''


def _read_wstr(buf, off):
    if off <= 0 or off + 2 > len(buf):
        return ''
    cur = off
    n = len(buf)
    while cur + 1 < n:
        if buf[cur] == 0 and buf[cur + 1] == 0:
            break
        cur += 2
    try:
        return buf[off:cur].decode('utf-16-le', errors='ignore')
    except Exception:
        return ''


def _resolve_lnk_binary(lnk_path):
    """Pure-Python MS-SHLLINK binary parser extracting target, workdir, args, and icon_location in <0.2ms."""
    import struct
    try:
        data = Path(lnk_path).read_bytes()
        if len(data) < 76 or data[:4] != b'\x4c\x00\x00\x00':
            return {}
        flags = struct.unpack_from('<I', data, 0x14)[0]
        icon_index = struct.unpack_from('<i', data, 0x38)[0]
        pos = 0x4C

        # 1. Skip LinkTargetIDList if present (HasLinkTargetIDList = 0x01)
        if flags & 0x01:
            if pos + 2 > len(data):
                return {}
            idlist_size = struct.unpack_from('<H', data, pos)[0]
            pos += 2 + idlist_size

        target = ''
        workdir = ''
        arguments = ''
        icon_path = ''

        # 2. Parse LinkInfo if present (HasLinkInfo = 0x02)
        if (flags & 0x02) and pos + 28 <= len(data):
            li_start = pos
            li_size, li_hdr_size, li_flags = struct.unpack_from('<III', data, pos)
            if li_size >= 28 and li_start + li_size <= len(data):
                local_base_off = struct.unpack_from('<I', data, li_start + 16)[0]
                common_suf_off = struct.unpack_from('<I', data, li_start + 24)[0]
                if li_flags & 0x01:  # VolumeIDAndLocalBasePath
                    base_str = ''
                    suf_str = ''
                    if li_hdr_size >= 36 and li_start + 36 <= len(data):
                        ubase_off, usuf_off = struct.unpack_from('<II', data, li_start + 28)
                        if ubase_off:
                            base_str = _read_wstr(data, li_start + ubase_off)
                        if usuf_off:
                            suf_str = _read_wstr(data, li_start + usuf_off)
                    if not base_str and local_base_off:
                        base_str = _read_cstr(data, li_start + local_base_off)
                    if not suf_str and common_suf_off:
                        suf_str = _read_cstr(data, li_start + common_suf_off)
                    if base_str:
                        target = (base_str + suf_str).strip()
            pos = li_start + li_size

        # 3. Parse StringData (NAME=0x04, RELATIVE_PATH=0x08, WORKING_DIR=0x10, ARGS=0x20, ICON_LOC=0x40)
        is_unicode = bool(flags & 0x80)
        def _read_counted():
            nonlocal pos
            if pos + 2 > len(data):
                return ''
            cnt = struct.unpack_from('<H', data, pos)[0]
            pos += 2
            byte_len = cnt * 2 if is_unicode else cnt
            if pos + byte_len > len(data):
                pos = len(data)
                return ''
            raw = data[pos:pos + byte_len]
            pos += byte_len
            if is_unicode:
                return raw.decode('utf-16-le', errors='ignore')
            return raw.decode('mbcs' if os.name == 'nt' else 'latin1', errors='ignore')

        if flags & 0x04:
            _read_counted()  # NAME_STRING
        rel_path = _read_counted() if (flags & 0x08) else ''
        if flags & 0x10:
            workdir = _expand_win_path(_read_counted())
        if flags & 0x20:
            arguments = _read_counted().strip()
        if flags & 0x40:
            icon_path = _expand_win_path(_read_counted())

        # Resolve relative path if LinkInfo was absent
        if not target and rel_path:
            try:
                cand = (Path(lnk_path).parent / rel_path).resolve()
                target = str(cand)
            except Exception:
                pass

        # Regex fallback for drive-letter executables inside LinkInfo/ExtraData
        if not target:
            m = re.search(rb'([A-Za-z]:\\[^\x00\r\n]{3,240}\.(?:exe|bat|cmd))', data, re.IGNORECASE)
            if m:
                target = _expand_win_path(m.group(1).decode('mbcs' if os.name == 'nt' else 'latin1', errors='ignore'))
        if not target:
            text16 = data.decode('utf-16-le', errors='ignore')
            m16 = re.search(r'([A-Za-z]:\\[^\x00\r\n"]{3,240}\.(?:exe|bat|cmd))', text16, re.IGNORECASE)
            if m16:
                target = _expand_win_path(m16.group(1))

        if target:
            target = _expand_win_path(target)
            if not workdir:
                workdir = str(Path(target).parent)
            if not icon_path:
                icon_path = target
                icon_index = 0
            return {
                'target': target,
                'working_dir': workdir,
                'arguments': arguments,
                'icon_path': icon_path,
                'icon_index': int(icon_index or 0),
            }
    except Exception:
        pass
    return {}


def _resolve_url_file(url_path):
    """Parse Windows .url shortcut (e.g. Steam steam://rungameid/... or Epic launcher shortcuts)."""
    info = {'target': '', 'arguments': '', 'working_dir': '', 'icon_path': '', 'icon_index': 0}
    try:
        cp = configparser.ConfigParser(interpolation=None)
        cp.read(str(url_path), encoding='utf-8-sig')
        if cp.has_section('InternetShortcut'):
            sec = cp['InternetShortcut']
            info['target'] = str(sec.get('URL', '')).strip()
            info['icon_path'] = _expand_win_path(sec.get('IconFile', ''))
            try:
                info['icon_index'] = int(str(sec.get('IconIndex', '0')).strip() or '0')
            except ValueError:
                info['icon_index'] = 0
    except Exception:
        try:
            raw = Path(url_path).read_text(encoding='utf-8', errors='ignore')
            for line in raw.splitlines():
                if '=' not in line:
                    continue
                k, v = line.split('=', 1)
                kl = k.strip().lower()
                if kl == 'url':
                    info['target'] = v.strip()
                elif kl == 'iconfile':
                    info['icon_path'] = _expand_win_path(v)
                elif kl == 'iconindex':
                    try:
                        info['icon_index'] = int(v.strip() or '0')
                    except ValueError:
                        pass
        except Exception:
            pass
    return info


_GENERIC_GAME_DIRS = {
    'bin', 'binaries', 'win64', 'win32', 'x64', 'x86', 'game', 'games', 'launcher',
    'shipping', 'release', 'retail', 'desktop', 'downloads', 'compressed', 'common',
    'steamapps', 'program files', 'program files (x86)', 'onedrive', 'users', 'windows',
    'system32', 'app', 'client', 'engine', 'content', 'win64mastermastersteampgo',
}


def clean_game_display_name(raw_stem, target_path=''):
    """Turn 'b1.exe - Shortcut (2)' into 'Black Myth Wukong' using its target folder when cryptic."""
    stem = str(raw_stem or '').strip()
    was_exe_shortcut = bool(re.search(r'\.exe\s*-\s*Shortcut(\s*\(\d+\))?$', stem, re.IGNORECASE))
    cleaned = re.sub(r'(\.exe)?\s*-\s*Shortcut(\s*\(\d+\))?$', '', stem, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r'\s*\(\d+\)$', '', cleaned).strip()
    # If shortcut was Windows auto-named '<exe>.exe - Shortcut' (e.g. b1, DS2, re9, GoWR, LariLauncher),
    # prefer the meaningful parent game folder name (e.g. 'Black Myth Wukong', 'Resident Evil Requiem')!
    if target_path and (was_exe_shortcut or len(cleaned) <= 5 or cleaned.lower() in ('launcher', 'larilauncher', 'b1', 'ds2', 're9', 'gowr', 'eldenring', 'kingdomcome')):
        try:
            tp = Path(target_path)
            for parent in tp.parents:
                pname = parent.name.strip()
                if not pname or len(pname) <= 2 or pname.endswith(':'):
                    break
                pl = pname.lower()
                if pl in _GENERIC_GAME_DIRS or pl.startswith('win64') or pl.startswith('win32'):
                    continue
                # Replace dots used as word separators (e.g. Kingdom.Come.Deliverance.II)
                nice = re.sub(r'\.(?=[A-Za-z0-9])', ' ', pname).strip()
                nice = re.sub(r'\s+', ' ', nice)
                if len(nice) >= 3:
                    return nice[:80]
        except Exception:
            pass
    return (cleaned or stem)[:80]


def resolve_shortcut(path_str):
    """Resolve any .exe, .lnk, .url, .bat, or .cmd path into target, working_dir, args, icon, and kind."""
    p = Path(str(path_str or '').strip())
    ext = p.suffix.lower()
    res = {
        'path': str(p),
        'name': p.stem,
        'ext': ext,
        'kind': 'exe',
        'target': str(p),
        'target_exists': p.is_file(),
        'arguments': '',
        'working_dir': str(p.parent) if p.parent else '',
        'icon_path': str(p),
        'icon_index': 0,
    }
    if ext == '.lnk':
        res['kind'] = 'shortcut'
        # Pure-Python MS-SHLLINK parser first (<0.2ms, zero COM thread issues), COM fallback second
        meta = _resolve_lnk_binary(p) or _resolve_lnk_com(p) or {}
        if meta.get('target'):
            res['target'] = meta['target']
            res['target_exists'] = Path(meta['target']).is_file()
        if meta.get('arguments'):
            res['arguments'] = meta['arguments']
        if meta.get('working_dir'):
            res['working_dir'] = meta['working_dir']
        elif res['target'] and Path(res['target']).is_file():
            res['working_dir'] = str(Path(res['target']).parent)
        ip = meta.get('icon_path') or ''
        if ip and Path(ip).is_file():
            res['icon_path'] = ip
            res['icon_index'] = int(meta.get('icon_index', 0) or 0)
        elif res['target'] and Path(res['target']).is_file():
            res['icon_path'] = res['target']
            res['icon_index'] = 0
        res['name'] = clean_game_display_name(p.stem, res['target'])
    elif ext == '.url':
        res['kind'] = 'shortcut'
        meta = _resolve_url_file(p)
        if meta.get('target'):
            res['target'] = meta['target']
            res['target_exists'] = True
            if meta['target'].lower().startswith('steam://'):
                res['kind'] = 'steam'
            elif 'epicgames' in meta['target'].lower():
                res['kind'] = 'epic'
        if meta.get('icon_path') and Path(meta['icon_path']).is_file():
            res['icon_path'] = meta['icon_path']
            res['icon_index'] = int(meta.get('icon_index', 0) or 0)
    elif ext in ('.bat', '.cmd'):
        res['kind'] = 'script'
    return res


def _extract_win32_icon_png(icon_source, icon_index=0, size=64):
    """Extract a crisp 64x64 transparent PNG icon from an .exe/.dll/.ico using 64-bit safe Win32 ctypes."""
    src = Path(str(icon_source or '').strip())
    if not src.is_file():
        return None
    ext = src.suffix.lower()
    if ext in ('.png', '.jpg', '.jpeg', '.webp', '.ico'):
        try:
            from PIL import Image
            with Image.open(str(src)) as im:
                im = im.convert('RGBA')
                im.thumbnail((size, size), Image.LANCZOS if hasattr(Image, 'LANCZOS') else 1)
                canvas = Image.new('RGBA', (size, size), (0, 0, 0, 0))
                ox = (size - im.width) // 2
                oy = (size - im.height) // 2
                canvas.paste(im, (ox, oy), im)
                out = io.BytesIO()
                canvas.save(out, format='PNG')
                return out.getvalue()
        except Exception:
            if ext == '.png':
                return src.read_bytes()
    if os.name != 'nt':
        return None
    try:
        from PIL import Image
        u32 = ctypes.windll.user32
        g32 = ctypes.windll.gdi32

        class ICONINFO(ctypes.Structure):
            _fields_ = [
                ('fIcon', wt.BOOL), ('xHotspot', wt.DWORD), ('yHotspot', wt.DWORD),
                ('hbmMask', wt.HBITMAP), ('hbmColor', wt.HBITMAP),
            ]

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ('biSize', wt.DWORD), ('biWidth', wt.LONG), ('biHeight', wt.LONG),
                ('biPlanes', wt.WORD), ('biBitCount', wt.WORD), ('biCompression', wt.DWORD),
                ('biSizeImage', wt.DWORD), ('biXPelsPerMeter', wt.LONG), ('biYPelsPerMeter', wt.LONG),
                ('biClrUsed', wt.DWORD), ('biClrImportant', wt.DWORD),
            ]

        u32.PrivateExtractIconsW.argtypes = [
            wt.LPCWSTR, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.POINTER(wt.HICON), ctypes.POINTER(wt.UINT), wt.UINT, wt.UINT,
        ]
        u32.PrivateExtractIconsW.restype = wt.UINT
        u32.GetIconInfo.argtypes = [wt.HICON, ctypes.POINTER(ICONINFO)]
        u32.GetIconInfo.restype = wt.BOOL
        u32.DestroyIcon.argtypes = [wt.HICON]
        u32.DestroyIcon.restype = wt.BOOL
        u32.GetDC.argtypes = [wt.HWND]
        u32.GetDC.restype = wt.HDC
        u32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        u32.ReleaseDC.restype = ctypes.c_int
        g32.CreateCompatibleDC.argtypes = [wt.HDC]
        g32.CreateCompatibleDC.restype = wt.HDC
        g32.DeleteDC.argtypes = [wt.HDC]
        g32.DeleteDC.restype = wt.BOOL
        g32.DeleteObject.argtypes = [wt.HGDIOBJ]
        g32.DeleteObject.restype = wt.BOOL
        g32.GetDIBits.argtypes = [
            wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT,
        ]
        g32.GetDIBits.restype = ctypes.c_int

        hicon = wt.HICON()
        icon_id = wt.UINT()
        n = u32.PrivateExtractIconsW(str(src), int(icon_index), size, size,
                                     ctypes.byref(hicon), ctypes.byref(icon_id), 1, 0)
        if n < 1 or not hicon.value:
            # Fallback: Windows Shell SHGetFileInfoW works on ANY .lnk, .url, .exe, or shell object!
            try:
                s32 = ctypes.windll.shell32

                class SHFILEINFOW(ctypes.Structure):
                    _fields_ = [
                        ('hIcon', wt.HICON), ('iIcon', ctypes.c_int),
                        ('dwAttributes', wt.DWORD),
                        ('szDisplayName', wt.WCHAR * 260),
                        ('szTypeName', wt.WCHAR * 80),
                    ]

                s32.SHGetFileInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(SHFILEINFOW), wt.UINT, wt.UINT]
                s32.SHGetFileInfoW.restype = ctypes.c_void_p
                shfi = SHFILEINFOW()
                # SHGFI_ICON (0x100) | SHGFI_LARGEICON (0x0)
                if s32.SHGetFileInfoW(str(src), 0, ctypes.byref(shfi), ctypes.sizeof(shfi), 0x100) and shfi.hIcon:
                    hicon = wt.HICON(shfi.hIcon)
            except Exception:
                pass
        if not hicon.value:
            return None
        try:
            ii = ICONINFO()
            if not u32.GetIconInfo(hicon, ctypes.byref(ii)):
                return None
            try:
                class BITMAP(ctypes.Structure):
                    _fields_ = [
                        ('bmType', wt.LONG), ('bmWidth', wt.LONG), ('bmHeight', wt.LONG),
                        ('bmWidthBytes', wt.LONG), ('bmPlanes', wt.WORD), ('bmBitsPixel', wt.WORD),
                        ('bmBits', ctypes.c_void_p),
                    ]
                g32.GetObjectW.argtypes = [wt.HGDIOBJ, ctypes.c_int, ctypes.c_void_p]
                g32.GetObjectW.restype = ctypes.c_int
                bmp_obj = BITMAP()
                bmp = ii.hbmColor or ii.hbmMask
                bw, bh = size, size
                if bmp and g32.GetObjectW(bmp, ctypes.sizeof(BITMAP), ctypes.byref(bmp_obj)):
                    if bmp_obj.bmWidth > 0 and bmp_obj.bmHeight > 0:
                        bw = int(bmp_obj.bmWidth)
                        bh = int(bmp_obj.bmHeight)
                        if not ii.hbmColor and bh == bw * 2:
                            bh = bw
                hdc = u32.GetDC(None)
                memdc = g32.CreateCompatibleDC(hdc)
                try:
                    bmi = BITMAPINFOHEADER()
                    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                    bmi.biWidth = bw
                    bmi.biHeight = -bh
                    bmi.biPlanes = 1
                    bmi.biBitCount = 32
                    buf = (ctypes.c_ubyte * (bw * bh * 4))()
                    g32.GetDIBits(memdc, bmp, 0, bh, buf, ctypes.byref(bmi), 0)
                    raw = bytearray(buf)
                    # Fix legacy 24-bit/non-alpha icons where every alpha byte is 0 but RGB has pixels
                    has_alpha = any(raw[i] != 0 for i in range(3, len(raw), 4))
                    if not has_alpha and ii.hbmMask:
                        mbuf = (ctypes.c_ubyte * (bw * bh * 4))()
                        g32.GetDIBits(memdc, ii.hbmMask, 0, bh, mbuf, ctypes.byref(bmi), 0)
                        for i in range(0, len(raw), 4):
                            raw[i + 3] = 0 if mbuf[i] > 128 else 255
                    elif not has_alpha:
                        for i in range(0, len(raw), 4):
                            if raw[i] or raw[i + 1] or raw[i + 2]:
                                raw[i + 3] = 255
                    im = Image.frombuffer('RGBA', (bw, bh), bytes(raw), 'raw', 'BGRA', 0, 1)
                    if im.getbbox() is None:
                        return None
                    if bw != size or bh != size:
                        im = im.resize((size, size), Image.LANCZOS if hasattr(Image, 'LANCZOS') else 1)
                    out = io.BytesIO()
                    im.save(out, format='PNG')
                    return out.getvalue()
                finally:
                    g32.DeleteDC(memdc)
                    u32.ReleaseDC(None, hdc)
            finally:
                if ii.hbmColor:
                    g32.DeleteObject(ii.hbmColor)
                if ii.hbmMask:
                    g32.DeleteObject(ii.hbmMask)
        finally:
            u32.DestroyIcon(hicon)
    except Exception:
        return None


def get_cached_icon_png(path_str, cache_dir, icon_path='', icon_index=0):
    """Extract and cache a 64x64 PNG icon for any game .exe/.lnk/.url; returns PNG bytes or None."""
    cdir = Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(f'{str(path_str).lower()}|{str(icon_path).lower()}|{int(icon_index)}'.encode('utf-8')).hexdigest()[:16]
    cached = cdir / f'{key}.png'
    if cached.is_file() and cached.stat().st_size > 64:
        return cached.read_bytes()
    src = icon_path
    idx = int(icon_index or 0)
    if not src or not Path(src).is_file():
        meta = resolve_shortcut(path_str)
        src = meta.get('icon_path') or meta.get('target') or path_str
        idx = int(meta.get('icon_index', 0) or 0)
    png = _extract_win32_icon_png(src, icon_index=idx, size=64)
    if png:
        try:
            cached.write_bytes(png)
        except OSError:
            pass
    return png


def _desktop_game_subfolders():
    """Find Desktop subfolders named like 'games' / 'My Games' across OneDrive, Local, and Public Desktop."""
    home = Path.home()
    pub = Path(os.environ.get('PUBLIC', r'C:\Users\Public'))
    roots = [
        home / 'OneDrive' / 'Desktop',
        home / 'Desktop',
        pub / 'Desktop',
    ]
    out = []
    seen = set()
    for r in roots:
        if not r.is_dir():
            continue
        try:
            for sub in sorted(r.iterdir(), key=lambda x: x.name.lower()):
                if not sub.is_dir():
                    continue
                if 'game' in sub.name.lower():
                    rp = str(sub.resolve()).lower()
                    if rp not in seen:
                        seen.add(rp)
                        out.append((f'Desktop\\{sub.name}', sub))
        except OSError:
            continue
    return out


def quick_game_folders():
    """Return existing quick-access Windows folders where games & shortcuts actually live."""
    home = Path.home()
    pub = Path(os.environ.get('PUBLIC', r'C:\Users\Public'))
    progdata = Path(os.environ.get('PROGRAMDATA', r'C:\ProgramData'))
    appdata = Path(os.environ.get('APPDATA', str(home / 'AppData' / 'Roaming')))
    cands = list(_desktop_game_subfolders()) + [
        ('Desktop', home / 'OneDrive' / 'Desktop'),
        ('Desktop', home / 'Desktop'),
        ('Public Desktop', pub / 'Desktop'),
        ('Start Menu', progdata / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs'),
        ('User Start Menu', appdata / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs'),
        ('Steam Games', Path(r'C:\Program Files (x86)\Steam\steamapps\common')),
        ('Steam (D:)', Path(r'D:\SteamLibrary\steamapps\common')),
        ('Epic Games', Path(r'C:\Program Files\Epic Games')),
        ('Games (D:)', Path(r'D:\Games')),
        ('game (D:)', Path(r'D:\game')),
        ('Xbox Games', Path(r'C:\XboxGames')),
    ]
    out = []
    seen = set()
    for label, p in cands:
        try:
            if p.is_dir():
                rp = str(p.resolve())
                if rp.lower() not in seen:
                    seen.add(rp.lower())
                    out.append({'label': label, 'path': str(p)})
        except OSError:
            continue
    return out


def _looks_like_non_game(name, target=''):
    low = f'{name} {Path(target).name if target else ""}'.lower()
    if any(tok in low for tok in SKIP_NAME_PATTERNS):
        return True
    if name.lower().endswith(('pdf', 'jpg', 'png', 'docx', 'xlsx')):
        return True
    return False


def scan_installed_games(limit=50):
    """Auto-discover installed PC games & shortcuts across Desktop\\games, Desktop, Steam, and Epic."""
    found = []
    seen_name = set()
    seen_target = set()

    def _add(name, path_str, source, meta=None, allow_missing=False):
        p_norm = str(path_str or '').strip()
        if not p_norm:
            return
        m = meta or resolve_shortcut(p_norm)
        tgt = str(m.get('target') or p_norm)
        exists = bool(m.get('target_exists', Path(tgt).is_file()))
        if not exists and not allow_missing:
            return
        clean_name = str(m.get('name') or name or '').strip()[:80]
        if not clean_name:
            clean_name = str(name or '').strip()[:80]
        if not clean_name:
            return
        if _looks_like_non_game(clean_name, tgt):
            return
        kn = clean_name.lower()
        kt = tgt.lower()
        if kn in seen_name or (kt and kt in seen_target):
            return
        seen_name.add(kn)
        if kt:
            seen_target.add(kt)
        found.append({
            'name': clean_name,
            'path': p_norm,
            'target': tgt,
            'target_exists': exists,
            'kind': m.get('kind', 'exe'),
            'icon_path': m.get('icon_path', ''),
            'icon_index': int(m.get('icon_index', 0) or 0),
            'source': source,
        })

    # 1. Desktop *game* subfolders FIRST (e.g. C:\Users\<user>\OneDrive\Desktop\games),
    #    then OneDrive Desktop, Local Desktop, Public Desktop.
    #    Sort entries so shortcuts whose target .exe actually exists on disk win over old moved duplicates!
    home = Path.home()
    pub = Path(os.environ.get('PUBLIC', r'C:\Users\Public'))
    desktop_sources = list(_desktop_game_subfolders()) + [
        ('Desktop', home / 'OneDrive' / 'Desktop'),
        ('Desktop', home / 'Desktop'),
        ('Public Desktop', pub / 'Desktop'),
    ]
    for src_label, folder in desktop_sources:
        if not folder.is_dir():
            continue
        is_game_sub = ('\\' in src_label)
        try:
            entries = []
            for entry in folder.iterdir():
                if not entry.is_file():
                    continue
                ext = entry.suffix.lower()
                if ext not in ('.lnk', '.url', '.exe'):
                    continue
                m = resolve_shortcut(entry)
                if ext == '.url':
                    tgt = (m.get('target') or '').lower()
                    if not tgt.startswith(('steam://', 'com.epicgames.launcher://', 'uplay://', 'origin://', 'xbox://')):
                        continue
                entries.append((entry, m))
            # Prefer shortcuts whose target .exe currently exists on disk, then shortest/cleanest filename
            entries.sort(key=lambda pair: (
                0 if pair[1].get('target_exists') else 1,
                len(pair[0].name),
                pair[0].name.lower(),
            ))
            for entry, m in entries:
                _add(m.get('name') or entry.stem, str(entry), src_label, meta=m, allow_missing=is_game_sub)
                if len(found) >= limit:
                    return found
        except OSError:
            continue

    # 2. Steam manifests (steamapps/appmanifest_*.acf)
    steam_roots = [
        Path(r'C:\Program Files (x86)\Steam\steamapps'),
        Path(r'D:\SteamLibrary\steamapps'),
        Path(r'E:\SteamLibrary\steamapps'),
    ]
    for sroot in steam_roots:
        if not sroot.is_dir():
            continue
        for acf in sroot.glob('appmanifest_*.acf'):
            try:
                txt = acf.read_text(encoding='utf-8', errors='ignore')
                m_name = re.search(r'"name"\s+"([^"]+)"', txt)
                m_dir = re.search(r'"installdir"\s+"([^"]+)"', txt)
                if not m_name or not m_dir:
                    continue
                gname = m_name.group(1).strip()
                gdir = sroot / 'common' / m_dir.group(1).strip()
                if not gdir.is_dir():
                    continue
                # Pick primary game exe (largest non-redist .exe inside installdir)
                exes = [
                    x for x in gdir.rglob('*.exe')
                    if x.is_file() and not _looks_like_non_game(x.stem)
                ]
                if exes:
                    best_exe = max(exes, key=lambda x: x.stat().st_size)
                    _add(gname, str(best_exe), 'Steam', meta={
                        'target': str(best_exe), 'kind': 'steam',
                        'icon_path': str(best_exe), 'icon_index': 0,
                    })
                if len(found) >= limit:
                    return found
            except Exception:
                continue

    # 3. Epic Games Launcher manifests
    epic_manifests = Path(os.environ.get('PROGRAMDATA', r'C:\ProgramData')) / 'Epic' / 'EpicGamesLauncher' / 'Data' / 'Manifests'
    if epic_manifests.is_dir():
        for mf in epic_manifests.glob('*.item'):
            try:
                obj = json.loads(mf.read_text(encoding='utf-8', errors='ignore'))
                gname = str(obj.get('DisplayName') or '').strip()
                loc = str(obj.get('InstallLocation') or '').strip()
                exe_rel = str(obj.get('LaunchExecutable') or '').strip()
                if gname and loc and exe_rel:
                    exe_full = Path(loc) / exe_rel
                    if exe_full.is_file():
                        _add(gname, str(exe_full), 'Epic Games', meta={
                            'target': str(exe_full), 'kind': 'epic',
                            'icon_path': str(exe_full), 'icon_index': 0,
                        })
                if len(found) >= limit:
                    return found
            except Exception:
                continue

    return found
