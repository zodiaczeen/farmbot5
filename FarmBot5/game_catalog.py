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
    'android studio', 'antigravity', 'farmbot', 'ldplayer', 'calibre', 'gimp', 'proton vpn',
    'nvidia app', 'logitech', 'fortect', 'oslink', 'discord', 'spotify', 'whatsapp', 'telegram',
    'obs studio', 'zoom', 'teams', 'slack', 'word', 'excel', 'powerpoint', 'onedrive', 'python',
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
        target = _expand_win_path(getattr(sc, 'Targetpath', '') or '')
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
        return {
            'target': target,
            'arguments': args,
            'working_dir': workdir,
            'icon_path': icon_path,
            'icon_index': icon_idx,
        }
    except Exception:
        return None


def _resolve_lnk_binary(lnk_path):
    """Lightweight pure-Python fallback to extract ASCII/UTF-16 local target path from MS-SHLLINK."""
    try:
        data = Path(lnk_path).read_bytes()
        if len(data) < 76 or data[:4] != b'\x4c\x00\x00\x00':
            return {}
        # Look for drive-letter path patterns ending in .exe/.bat/.cmd
        m = re.search(rb'([A-Za-z]:\\[^\x00\r\n]{3,240}\.(?:exe|bat|cmd))', data, re.IGNORECASE)
        if m:
            cand = m.group(1).decode('mbcs' if os.name == 'nt' else 'latin1', errors='ignore')
            if Path(cand).is_file():
                return {'target': cand, 'working_dir': str(Path(cand).parent), 'arguments': '', 'icon_path': cand, 'icon_index': 0}
        # UTF-16LE scan
        text16 = data.decode('utf-16-le', errors='ignore')
        m16 = re.search(r'([A-Za-z]:\\[^\x00\r\n"]{3,240}\.(?:exe|bat|cmd))', text16, re.IGNORECASE)
        if m16:
            cand = m16.group(1)
            if Path(cand).is_file():
                return {'target': cand, 'working_dir': str(Path(cand).parent), 'arguments': '', 'icon_path': cand, 'icon_index': 0}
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
        'arguments': '',
        'working_dir': str(p.parent) if p.parent else '',
        'icon_path': str(p),
        'icon_index': 0,
    }
    if ext == '.lnk':
        res['kind'] = 'shortcut'
        meta = _resolve_lnk_com(p) or _resolve_lnk_binary(p) or {}
        if meta.get('target'):
            res['target'] = meta['target']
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
    elif ext == '.url':
        res['kind'] = 'steam' if False else 'shortcut'
        meta = _resolve_url_file(p)
        if meta.get('target'):
            res['target'] = meta['target']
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
            return None
        try:
            ii = ICONINFO()
            if not u32.GetIconInfo(hicon, ctypes.byref(ii)):
                return None
            try:
                hdc = u32.GetDC(None)
                memdc = g32.CreateCompatibleDC(hdc)
                try:
                    bmi = BITMAPINFOHEADER()
                    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                    bmi.biWidth = size
                    bmi.biHeight = -size
                    bmi.biPlanes = 1
                    bmi.biBitCount = 32
                    buf = (ctypes.c_ubyte * (size * size * 4))()
                    bmp = ii.hbmColor or ii.hbmMask
                    g32.GetDIBits(memdc, bmp, 0, size, buf, ctypes.byref(bmi), 0)
                    im = Image.frombuffer('RGBA', (size, size), bytes(buf), 'raw', 'BGRA', 0, 1)
                    # Check if image is completely transparent (legacy mask-only icon)
                    if im.getbbox() is None:
                        return None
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


def quick_game_folders():
    """Return existing quick-access Windows folders where games & shortcuts actually live."""
    home = Path.home()
    pub = Path(os.environ.get('PUBLIC', r'C:\Users\Public'))
    progdata = Path(os.environ.get('PROGRAMDATA', r'C:\ProgramData'))
    appdata = Path(os.environ.get('APPDATA', str(home / 'AppData' / 'Roaming')))
    cands = [
        ('Desktop', home / 'OneDrive' / 'Desktop'),
        ('Desktop', home / 'Desktop'),
        ('Public Desktop', pub / 'Desktop'),
        ('Start Menu', progdata / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs'),
        ('User Start Menu', appdata / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs'),
        ('Steam Games', Path(r'C:\Program Files (x86)\Steam\steamapps\common')),
        ('Steam (D:)', Path(r'D:\SteamLibrary\steamapps\common')),
        ('Epic Games', Path(r'C:\Program Files\Epic Games')),
        ('Games (D:)', Path(r'D:\Games')),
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


def scan_installed_games(limit=40):
    """Auto-discover installed PC games & shortcuts across Desktop, Public Desktop, Steam, and Epic."""
    found = []
    seen = set()

    def _add(name, path_str, source, meta=None):
        clean_name = str(name or '').strip()[:80]
        if not clean_name:
            return
        p_norm = str(path_str or '').strip()
        if not p_norm:
            return
        k = clean_name.lower()
        if k in seen:
            return
        m = meta or resolve_shortcut(p_norm)
        if _looks_like_non_game(clean_name, m.get('target', '')):
            return
        seen.add(k)
        found.append({
            'name': clean_name,
            'path': p_norm,
            'target': m.get('target', p_norm),
            'kind': m.get('kind', 'exe'),
            'icon_path': m.get('icon_path', ''),
            'icon_index': int(m.get('icon_index', 0) or 0),
            'source': source,
        })

    # 1. Desktop shortcuts (.lnk / .url / .exe) across OneDrive Desktop, Local Desktop, Public Desktop
    home = Path.home()
    pub = Path(os.environ.get('PUBLIC', r'C:\Users\Public'))
    for src_label, folder in (
        ('Desktop', home / 'OneDrive' / 'Desktop'),
        ('Desktop', home / 'Desktop'),
        ('Public Desktop', pub / 'Desktop'),
    ):
        if not folder.is_dir():
            continue
        try:
            for entry in sorted(folder.iterdir(), key=lambda x: x.name.lower()):
                if not entry.is_file():
                    continue
                ext = entry.suffix.lower()
                if ext not in ('.lnk', '.url', '.exe'):
                    continue
                if ext == '.url':
                    m = resolve_shortcut(entry)
                    tgt = (m.get('target') or '').lower()
                    # Only include launcher URLs (Steam/Epic/Xbox/Uplay/EA), skip random web bookmarks!
                    if not tgt.startswith(('steam://', 'com.epicgames.launcher://', 'uplay://', 'origin://', 'xbox://')):
                        continue
                    _add(entry.stem, str(entry), src_label, meta=m)
                else:
                    _add(entry.stem, str(entry), src_label)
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
