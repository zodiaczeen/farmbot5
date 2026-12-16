"""Qt Windows desktop shell for FarmBot 5; launches host.py using the verified worker Python."""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, QStandardPaths
from PySide6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPixmap
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
)

HERE = Path(sys.executable if getattr(sys, 'frozen', False) else __file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def locate_host_script():
    """Find host.py beside the executable, script, or PyInstaller _internal bundle."""
    candidates = [HERE / 'host.py', HERE / '_internal' / 'host.py']
    meipass = getattr(sys, '_MEIPASS', None)
    if meipass:
        candidates.append(Path(meipass) / 'host.py')
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError('host.py not found beside FarmBot5 executable')


def _host_module():
    host_dir = str(locate_host_script().parent)
    if host_dir not in sys.path:
        sys.path.insert(0, host_dir)
    import host
    return host


def resolve_worker_python(root, explicit=None, saved=None):
    """Select a verified worker Python (with cv2/numpy/pytesseract/PIL) if available."""
    host = _host_module()
    probe_python = host.probe_python
    root = Path(root)
    desktop_py = None
    try:
        desktop_py = json.loads((root / 'farmbot_desktop.json').read_text(encoding='utf-8-sig')).get('python')
    except (OSError, ValueError):
        pass

    # If explicitly passed via CLI, verify it first; if valid use it directly.
    if explicit:
        info = probe_python(explicit)
        if info['ok']:
            return info['path'], info

    # Check configured/saved paths, preferring one that actually has cv2 & worker deps.
    for cand in (desktop_py, saved):
        if cand:
            info = probe_python(cand)
            if info['ok']:
                return info['path'], info

    # Auto-discover a verified worker Python on the system.
    discovered = host.discover_worker_python(root, preferred=explicit or desktop_py or saved)
    info = probe_python(discovered)
    return (info['path'] or discovered), info


def rotate_log_if_large(log_path, max_bytes=5 * 1024 * 1024):
    try:
        if log_path.is_file() and log_path.stat().st_size > max_bytes:
            old = log_path.with_suffix('.log.old')
            if old.exists():
                old.unlink()
            log_path.rename(old)
    except OSError:
        pass


def startup_shortcut_path():
    appdata = os.environ.get('APPDATA', str(Path.home() / 'AppData' / 'Roaming'))
    return Path(appdata) / 'Microsoft' / 'Windows' / 'Start Menu' / 'Programs' / 'Startup' / 'FarmBot 5.lnk'


def is_autostart_enabled():
    return startup_shortcut_path().is_file()


def set_autostart_enabled(enabled, root):
    shortcut = startup_shortcut_path()
    if not enabled:
        if shortcut.exists():
            shortcut.unlink()
        return False
    shortcut.parent.mkdir(parents=True, exist_ok=True)
    if getattr(sys, 'frozen', False):
        target = str(Path(sys.executable).resolve())
        args = f'--hidden --root "{Path(root).resolve()}"'
        workdir = str(Path(sys.executable).resolve().parent)
    else:
        pyw = Path(sys.executable).with_name('pythonw.exe')
        target = str(pyw if pyw.is_file() else Path(sys.executable).resolve())
        args = f'"{Path(__file__).resolve()}" --hidden --root "{Path(root).resolve()}"'
        workdir = str(Path(__file__).resolve().parent)
    ps_cmd = (
        '$ws = New-Object -ComObject WScript.Shell; '
        '$sc = $ws.CreateShortcut($env:FARMBOT_SHORTCUT); '
        '$sc.TargetPath = $env:FARMBOT_TARGET; '
        '$sc.Arguments = $env:FARMBOT_ARGS; '
        '$sc.WorkingDirectory = $env:FARMBOT_WORKDIR; '
        '$sc.Save()'
    )
    subprocess.run(
        ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', ps_cmd],
        env=dict(os.environ, FARMBOT_SHORTCUT=str(shortcut), FARMBOT_TARGET=target,
                 FARMBOT_ARGS=args, FARMBOT_WORKDIR=workdir),
        check=True,
        creationflags=CREATE_NO_WINDOW,
        timeout=12,
    )
    return shortcut.is_file()


def make_qr_pixmap(text, target_px=260):
    host_dir = str(locate_host_script().parent)
    if host_dir not in sys.path:
        sys.path.insert(0, host_dir)
    import mini_qr
    mat = mini_qr.make_matrix(text)
    n = len(mat)
    border = 4
    total = n + 2 * border
    img = QImage(total, total, QImage.Format.Format_RGB32)
    img.fill(QColor('#ffffff'))
    dark_rgb = QColor('#0e0b16').rgb()
    for r, row in enumerate(mat):
        for c, dark in enumerate(row):
            if dark:
                img.setPixel(c + border, r + border, dark_rgb)
    return QPixmap.fromImage(img).scaled(
        target_px, target_px, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation
    )


def make_app_icon():
    pix = QPixmap(64, 64)
    pix.fill(QColor('#7544d5'))
    painter = QPainter(pix)
    painter.setPen(QColor('white'))
    painter.setFont(QFont('Segoe UI', 34, QFont.Weight.Bold))
    painter.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, 'F')
    painter.end()
    return QIcon(pix)


class Shell(QMainWindow):
    def __init__(self, root, python, port=8765, hidden=False):
        super().__init__()
        self.root = Path(root).resolve()
        self.python = python
        self.port = int(port)
        self.hidden = hidden
        self.quitting = False
        self.quit_in_progress = False
        self.host = None
        self.log_handle = None
        self.log_path = self.root / 'farmbot5_host.log'
        self.qt = None
        self.cookie_loaded = False

        self.setWindowTitle('FarmBot 8 | Control Center')
        self.setMinimumSize(420, 360)
        self._fit_window_on_screen(initial=True)

        self.url = QUrl(f'http://127.0.0.1:{self.port}/')
        self.view = QWebEngineView()
        try:
            from PyQt6.QtWebEngineCore import QWebEngineSettings
            ws = self.view.settings()
            ws.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard, True)
            ws.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanPaste, True)
        except Exception:
            pass
        self.view.page().profile().downloadRequested.connect(self.handle_download)
        self.setCentralWidget(self.view)

        icon = make_app_icon()
        self.setWindowIcon(icon)

        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip('FarmBot 5.2 Control Center (Always On)')
        tray_menu = QMenu()
        tray_menu.addAction('Open FarmBot', self.bring_to_front)
        tray_menu.addAction('Pair Android', self.pair)
        tray_menu.addAction('Toggle desktop access', self.toggle_desktop_access)
        self.tray_autostart = tray_menu.addAction('Start on Windows login (tray)')
        self.tray_autostart.setCheckable(True)
        self.tray_autostart.setChecked(is_autostart_enabled())
        self.tray_autostart.triggered.connect(self.toggle_autostart)
        tray_menu.addAction('Reload interface', self.reload_view)
        tray_menu.addSeparator()
        tray_menu.addAction('Stop workers and quit', self.quit_app)
        self.tray.setContextMenu(tray_menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

        menu = self.menuBar().addMenu('FarmBot')
        menu.addAction('Pair Android', self.pair)
        menu.addAction('Toggle desktop access', self.toggle_desktop_access)
        self.menu_autostart = menu.addAction('Start on Windows login (tray)')
        self.menu_autostart.setCheckable(True)
        self.menu_autostart.setChecked(is_autostart_enabled())
        self.menu_autostart.triggered.connect(self.toggle_autostart)
        menu.addAction('Reload interface', self.reload_view)
        menu.addSeparator()
        menu.addAction('Open engine folder', self.open_engine_folder)
        menu.addAction('Open host log', self.open_host_log)
        menu.addSeparator()
        menu.addAction('Stop workers and quit', self.quit_app)

        self.attached_external_host = False
        port_busy = False
        with socket.socket() as sock:
            port_busy = (sock.connect_ex(('127.0.0.1', self.port)) == 0)

        if port_busy:
            # Attach cleanly if an independent background FarmBot Host Service is already running!
            attached = False
            try:
                with urllib.request.urlopen(self.url.toString() + 'api/health', timeout=1.0) as r:
                    if r.status == 200:
                        health = json.loads(r.read())
                        # Never silently attach a viewer to another engine/build.
                        attached = health.get('service') == 'farmbot'
                if attached:
                    token = self._read_host_settings()['token']
                    req = urllib.request.Request(self.url.toString() + 'api/identity',
                                                 headers={'Authorization': 'Bearer ' + token})
                    with urllib.request.urlopen(req, timeout=2.0) as r:
                        identity = json.loads(r.read())
                    if Path(identity.get('engine_root', '')).resolve() != self.root:
                        raise RuntimeError('Existing host uses a different engine folder')
                    # Allow attaching cleanly whenever the running background host serves the SAME engine root
                    # and is on the same or newer major release (prevents thin desktop viewer from blocking v7 host upgrades).
                    running_build = str(identity.get('build') or '')
                    local_build = str(_host_module().APK_VERSION_NAME or '')
                    try:
                        r_maj = int(running_build.split('.')[0]) if running_build else 0
                        l_maj = int(local_build.split('.')[0]) if local_build else 0
                    except ValueError:
                        r_maj, l_maj = 0, 0
                    if r_maj and l_maj and r_maj < l_maj:
                        raise RuntimeError('Existing host major version is older; restart background host')
            except Exception:
                attached = False
            if not attached:
                raise RuntimeError(
                    f'Port {self.port} has an older or different host. Stop the previous background host, then reopen FarmBot. Requested engine: {self.root}'
                )
            self.attached_external_host = True
            self.host = None
            menu.addAction('Close viewer (keep background host running)', self._close_viewer_only)
        else:
            self.start_host()
        self.attempts = 0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check_ready)
        self.timer.start(350)

    def _on_tray_activated(self, reason):
        if reason in (
            QSystemTrayIcon.ActivationReason.DoubleClick,
            QSystemTrayIcon.ActivationReason.Trigger,
        ):
            self.bring_to_front()

    def _fit_window_on_screen(self, initial=False):
        """Ensure the title bar and all 4 outer frame borders stay inside the visible desktop at any Windows DPI."""
        screen = self.screen() or QApplication.primaryScreen()
        if not screen:
            if initial:
                self.resize(1024, 640)
            return
        avail = screen.availableGeometry()
        fg = self.frameGeometry()
        cg = self.geometry()
        chrome_w = max(0, fg.width() - cg.width())
        chrome_h = max(0, fg.height() - cg.height())
        max_client_w = max(1, avail.width() - chrome_w)
        max_client_h = max(1, avail.height() - chrome_h)
        min_client_w = min(420, max_client_w)
        min_client_h = min(360, max_client_h)
        if initial:
            target_outer_w = min(1160, max(min_client_w + chrome_w, int(avail.width() * 0.92)))
            target_outer_h = min(760, max(min_client_h + chrome_h, int(avail.height() * 0.88)))
            cw = max(min_client_w, min(target_outer_w - chrome_w, max_client_w))
            ch = max(min_client_h, min(target_outer_h - chrome_h, max_client_h))
            self.resize(cw, ch)
            outer_w = cw + chrome_w
            outer_h = ch + chrome_h
            x = avail.x() + max(0, (avail.width() - outer_w) // 2)
            y = avail.y() + max(0, (avail.height() - outer_h) // 2)
            self.move(x, y)
            return
        cur_outer_w = fg.width()
        cur_outer_h = fg.height()
        if cur_outer_w > avail.width() or cur_outer_h > avail.height():
            cw = max(min_client_w, min(cg.width(), max_client_w))
            ch = max(min_client_h, min(cg.height(), max_client_h))
            self.resize(cw, ch)
            fg = self.frameGeometry()
            cur_outer_w = min(fg.width(), avail.width())
            cur_outer_h = min(fg.height(), avail.height())
        max_x = avail.x() + max(0, avail.width() - cur_outer_w)
        max_y = avail.y() + max(0, avail.height() - cur_outer_h)
        nx = min(max(fg.x(), avail.x()), max_x)
        ny = min(max(fg.y(), avail.y()), max_y)
        if nx != fg.x() or ny != fg.y():
            self.move(nx, ny)

    def bring_to_front(self):
        self.showNormal()
        self._fit_window_on_screen(initial=False)
        self.raise_()
        self.activateWindow()

    def reload_view(self):
        self.view.load(self.url)

    def open_engine_folder(self):
        try:
            os.startfile(str(self.root))
        except OSError as exc:
            QMessageBox.warning(self, 'Cannot open folder', str(exc))

    def open_host_log(self):
        try:
            if self.log_path.is_file():
                os.startfile(str(self.log_path))
            else:
                QMessageBox.information(self, 'Host log', 'No host log file created yet.')
        except OSError as exc:
            QMessageBox.warning(self, 'Cannot open log', str(exc))

    def handle_download(self, download):
        suggested = Path(download.downloadFileName() or download.suggestedFileName() or 'FarmBot-export').name
        ext = Path(suggested).suffix.lower()
        labels = {'.pdf':'PDF report', '.txt':'Text report', '.json':'JSON data', '.zip':'Support bundle',
                  '.csv':'CSV data', '.apk':'Android package'}
        filters = (labels[ext] + ' (*' + ext + ');;') if ext in labels else ''
        folder = QStandardPaths.writableLocation(QStandardPaths.DownloadLocation) or str(Path.home())
        target, _ = QFileDialog.getSaveFileName(
            self, 'Save FarmBot export', str(Path(folder) / suggested), filters + 'All files (*.*)')
        if not target:
            download.cancel()
            return
        path = Path(target)
        if ext in labels and not path.suffix:
            path = path.with_suffix(ext)
            if path.exists() and QMessageBox.question(self, 'Replace file?', str(path)) != QMessageBox.Yes:
                download.cancel()
                return
        download.setDownloadDirectory(str(path.parent))
        download.setDownloadFileName(path.name)

        def finished():
            if not download.isFinished():
                return
            state = download.state()
            if state == type(state).DownloadInterrupted:
                QMessageBox.warning(self, 'Download interrupted', download.interruptReasonString())
            elif state == type(state).DownloadCompleted:
                self.statusBar().showMessage('Saved ' + str(path), 8000)
        download.isFinishedChanged.connect(finished)
        download.accept()

    def start_host(self):
        rotate_log_if_large(self.log_path)
        host_script = locate_host_script()
        env = os.environ.copy()
        self.log_handle = open(self.log_path, 'a', encoding='utf-8')
        self.host = subprocess.Popen(
            [
                self.python,
                '-u',
                str(host_script),
                '--root',
                str(self.root),
                '--python',
                self.python,
                '--port',
                str(self.port),
            ],
            cwd=str(self.root),
            stdout=self.log_handle,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
            env=env,
        )

    def _tail_host_log(self, lines=15):
        try:
            text = self.log_path.read_text(encoding='utf-8', errors='replace').splitlines()
            return '\n'.join(text[-lines:])
        except OSError:
            return '(host log unreadable)'

    def _read_host_settings(self):
        return json.loads((self.root / 'farmbot5_host.json').read_text(encoding='utf-8-sig'))

    def check_ready(self):
        self.attempts += 1
        host_dead = (not self.attached_external_host) and (self.host is None or self.host.poll() is not None)
        if host_dead or self.attempts > 50:
            self.timer.stop()
            snippet = self._tail_host_log()
            QMessageBox.critical(
                self,
                'FarmBot host failed to start',
                f'The background controller exited or timed out.\n\nRecent host log:\n{snippet}',
            )
            self._cleanup_and_exit()
            return
        try:
            with urllib.request.urlopen(self.url.toString() + 'api/health', timeout=0.4) as r:
                if r.status != 200:
                    return
            token = self._read_host_settings()['token']
            self.timer.stop()
            self._inject_cookie_and_load(token)
        except Exception:
            pass

    def _inject_cookie_and_load(self, token):
        store = self.view.page().profile().cookieStore()
        cookie = QNetworkCookie(b'fb_session', token.encode('utf-8'))
        cookie.setDomain('127.0.0.1')
        cookie.setPath('/')
        cookie.setHttpOnly(True)

        def on_added(added_cookie):
            if added_cookie.name() == b'fb_session' and not self.cookie_loaded:
                self.cookie_loaded = True
                try:
                    store.cookieAdded.disconnect(on_added)
                except Exception:
                    pass
                self.view.load(self.url)

        store.cookieAdded.connect(on_added)
        store.setCookie(cookie, self.url)

        def fallback_load():
            if not self.cookie_loaded:
                self.cookie_loaded = True
                try:
                    store.cookieAdded.disconnect(on_added)
                except Exception:
                    pass
                self.view.load(self.url)

        QTimer.singleShot(450, fallback_load)

    def toggle_autostart(self, checked):
        try:
            enabled = set_autostart_enabled(bool(checked), self.root)
            self.tray_autostart.setChecked(enabled)
            self.menu_autostart.setChecked(enabled)
            QMessageBox.information(
                self,
                'Windows Startup Updated',
                'FarmBot 5 will start minimized in the system tray when Windows boots.'
                if enabled
                else 'Removed FarmBot 5 from Windows startup.',
            )
        except Exception as exc:
            actual = is_autostart_enabled()
            self.tray_autostart.setChecked(actual)
            self.menu_autostart.setChecked(actual)
            QMessageBox.warning(self, 'Startup toggle failed', str(exc))

    def pair(self):
        try:
            token = self._read_host_settings()['token']
            cf_url = ''
            magic_url = ''
            lan_urls = []
            try:
                req = urllib.request.Request(
                    f'http://127.0.0.1:{self.port}/api/pair-info',
                    headers={'Authorization': f'Bearer {token}'},
                )
                with urllib.request.urlopen(req, timeout=4) as r:
                    pinfo = json.loads(r.read().decode('utf-8'))
                    cf_url = pinfo.get('active_url', '')
                    magic_url = pinfo.get('magic_url', '')
                    lan_urls = pinfo.get('lan_urls', [])
            except Exception:
                pass

            dlg = QDialog(self)
            dlg.setWindowTitle('Connect Phone — 1-Scan QR')
            dlg.setMinimumWidth(440)
            lay = QVBoxLayout(dlg)

            title = QLabel('<b>Scan this QR with your Phone Camera</b>' if magic_url else '<b>Connect your phone</b>')
            title.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lay.addWidget(title)

            if magic_url:
                qr_lbl = QLabel()
                qr_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
                qr_lbl.setPixmap(make_qr_pixmap(magic_url, 260))
                lay.addWidget(qr_lbl)
                hint = QLabel(
                    f'Scan with your phone camera or share this link on WhatsApp.<br>'
                    f'Choose <b>Open in FarmBot App</b> or <b>Continue in Chrome</b>.<br>'
                    f'Cloudflare URL: <code>{cf_url}</code>'
                )
                hint.setWordWrap(True)
                hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
                lay.addWidget(hint)
                QApplication.clipboard().setText(magic_url)
            else:
                hint = QLabel(
                    'Cloudflare Tunnel is starting up.<br>'
                    'Wait a few seconds and click <b>Connect Phone</b> again, or use Diagnostics → Cloudflare Tunnel.'
                )
                hint.setWordWrap(True)
                hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
                lay.addWidget(hint)
                QApplication.clipboard().setText(token)

            if lan_urls:
                label = QLabel('On trusted Wi-Fi, enter this PC address and the pairing key in FarmBot.')
                label.setWordWrap(True)
                lay.addWidget(label)
                addr = QLineEdit(lan_urls[0])
                addr.setReadOnly(True)
                lay.addWidget(addr)
            key_box = QLineEdit(magic_url or token)
            key_box.setReadOnly(True)
            lay.addWidget(key_box)

            btn_row = QHBoxLayout()
            if magic_url:
                copy_magic = QPushButton('Copy 1-Tap Link')
                copy_magic.clicked.connect(lambda: QApplication.clipboard().setText(magic_url))
                btn_row.addWidget(copy_magic)
            copy_key = QPushButton('Copy Key Only')
            copy_key.clicked.connect(lambda: QApplication.clipboard().setText(token))
            btn_row.addWidget(copy_key)
            close_btn = QPushButton('Close')
            close_btn.clicked.connect(dlg.accept)
            btn_row.addWidget(close_btn)
            lay.addLayout(btn_row)
            dlg.exec()
        except Exception as exc:
            QMessageBox.warning(self, 'Pairing unavailable', str(exc))

    def toggle_desktop_access(self):
        try:
            settings = self._read_host_settings()
            token = settings['token']
            next_state = not bool(settings.get('remote_desktop', False))
            label = 'ENABLE' if next_state else 'DISABLE'
            answer = QMessageBox.question(
                self,
                'Remote Desktop Access',
                f'{label} remote desktop snapshots and input?\n\n'
                'Both workers must be stopped before changing this setting.',
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            payload = json.dumps({'enabled': next_state}).encode('utf-8')
            req = urllib.request.Request(
                self.url.toString() + 'api/remote-desktop',
                data=payload,
                headers={'Content-Type': 'application/json', 'Cookie': 'fb_session=' + token},
            )
            with urllib.request.urlopen(req, timeout=4) as r:
                r.read()
            QMessageBox.information(
                self,
                'Remote Desktop Updated',
                f'Remote desktop access is now {"ENABLED" if next_state else "DISABLED"}.',
            )
            self.view.load(self.url)
        except Exception as exc:
            QMessageBox.warning(self, 'Cannot update desktop access', str(exc))

    def closeEvent(self, event):
        if self.quitting:
            event.accept()
            return
        event.ignore()
        self.hide()
        self.tray.showMessage('FarmBot 5', 'Still running in the system tray. Right-click the tray icon to quit safely.')

    def _close_viewer_only(self):
        self.quitting = True
        self.tray.hide()
        QApplication.quit()

    def quit_app(self):
        if self.quit_in_progress:
            return
        if self.attached_external_host:
            answer = QMessageBox.question(
                self,
                'Close FarmBot Desktop Viewer',
                'Connected to the background FarmBot Host Service.\n\nClose this desktop window while keeping the background host & phone access running?',
            )
            if answer == QMessageBox.StandardButton.Yes:
                self._close_viewer_only()
            return
        answer = QMessageBox.question(
            self,
            'Quit FarmBot 5',
            'Request safe stop for both workers and close FarmBot 5?',
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        # If host process is already gone, exit cleanly without trapping the user.
        if self.host is None or self.host.poll() is not None:
            self._cleanup_and_exit()
            return

        self.quit_in_progress = True
        try:
            token = self._read_host_settings()['token']
            req = urllib.request.Request(
                self.url.toString() + 'api/action',
                data=b'{"serial":"all","action":"stop"}',
                headers={'Content-Type': 'application/json', 'Cookie': 'fb_session=' + token},
            )
            urllib.request.urlopen(req, timeout=3).close()
            self.quit_deadline = time.monotonic() + 25.0
            self.quit_token = token
            self.qt = QTimer(self)
            self.qt.timeout.connect(self.wait_quit)
            self.qt.start(400)
        except Exception as exc:
            self.quit_in_progress = False
            force = QMessageBox.question(
                self,
                'Host unreachable',
                f'Could not contact the host to stop workers cleanly ({exc}).\n\nTerminate host and exit anyway?',
            )
            if force == QMessageBox.StandardButton.Yes:
                self._cleanup_and_exit()

    def wait_quit(self):
        if self.host is None or self.host.poll() is not None:
            self._cleanup_and_exit()
            return
        try:
            req = urllib.request.Request(
                self.url.toString() + 'api/status',
                headers={'Cookie': 'fb_session=' + self.quit_token},
            )
            with urllib.request.urlopen(req, timeout=2) as resp:
                data = json.load(resp)
            if any(a.get('running') for a in data.get('accounts', [])):
                if time.monotonic() > self.quit_deadline:
                    if self.qt:
                        self.qt.stop()
                    self.quit_in_progress = False
                    force = QMessageBox.question(
                        self,
                        'Workers still stopping',
                        'Workers have not stopped after 25 seconds.\n\nForce terminate and exit now?',
                    )
                    if force == QMessageBox.StandardButton.Yes:
                        self._cleanup_and_exit()
                return
            self._cleanup_and_exit()
        except Exception as exc:
            if time.monotonic() >= self.quit_deadline:
                self.qt.stop()
                self.quit_in_progress = False
                QMessageBox.warning(self, 'Shutdown pending',
                                    f'Could not confirm that the workers stopped ({exc}). Retry shutdown when the host responds.')

    def _cleanup_and_exit(self):
        if self.qt:
            self.qt.stop()
            self.qt = None
        if self.timer.isActive():
            self.timer.stop()
        if self.host is not None and self.host.poll() is None:
            try:
                self.host.terminate()
                self.host.wait(timeout=5)
            except Exception:
                try:
                    self.host.kill()
                except Exception:
                    pass
        if self.log_handle is not None:
            try:
                self.log_handle.close()
            except Exception:
                pass
            self.log_handle = None
        self.quitting = True
        self.tray.hide()
        QApplication.quit()


def main():
    parser = argparse.ArgumentParser(description='FarmBot 5 Desktop Control Center')
    parser.add_argument('--root', help='Path to cocbot/astra engine directory')
    parser.add_argument('--python', help='Path to worker Python executable')
    parser.add_argument('--port', type=int, default=8765, help='Loopback HTTP port')
    parser.add_argument('--hidden', action='store_true', help='Start minimized in system tray')
    args = parser.parse_args()

    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)

    prefs = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'FarmBot5' / 'launcher.json'
    try:
        saved = json.loads(prefs.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        saved = {}

    default_root = HERE.parent / 'astra'
    if not (default_root / 'farmbot_worker.py').exists() and (HERE.parent.parent / 'astra' / 'farmbot_worker.py').exists():
        default_root = HERE.parent.parent / 'astra'
    # A portable build beside a repository belongs to that repository. The
    # global installed-app preference must not redirect it into an older tree.
    nearby = next((parent / 'astra' for parent in HERE.parents
                   if (parent / 'astra' / 'farmbot_worker.py').is_file()), None)
    root = Path(args.root or nearby or saved.get('root') or default_root)
    if not (root / 'farmbot_worker.py').exists():
        selected = QFileDialog.getExistingDirectory(None, 'Select existing cocbot/astra engine folder')
        if not selected:
            return 1
        root = Path(selected)
    if not (root / 'farmbot_worker.py').exists():
        QMessageBox.critical(None, 'Invalid engine folder', 'Select the folder containing farmbot_worker.py.')
        return 1

    python_exe, py_info = resolve_worker_python(root, explicit=args.python, saved=saved.get('python'))
    if not py_info.get('ok'):
        picked, _ = QFileDialog.getOpenFileName(
            None,
            'Select worker python.exe (requires cv2, numpy, pytesseract, PIL)',
            str(Path(python_exe).parent) if python_exe else str(Path.home()),
            'Python executable (python.exe);;All files (*.*)',
        )
        if picked:
            python_exe, py_info = resolve_worker_python(root, explicit=picked)
    if not python_exe or not Path(python_exe).is_file():
        QMessageBox.critical(
            None,
            'Worker Python not found',
            'Could not locate a Python executable. Run with --python pointing to your Python 3.8 worker interpreter.',
        )
        return 1

    if not py_info.get('ok'):
        QMessageBox.warning(
            None,
            'Worker Python warning',
            f'Selected Python ({python_exe}) reported: {py_info.get("error", "missing packages")}.\n'
            'You can change it anytime inside the Diagnostics tab.',
        )

    try:
        prefs.parent.mkdir(parents=True, exist_ok=True)
        prefs.write_text(json.dumps({'root': str(root.resolve()), 'python': python_exe}, indent=2), encoding='utf-8')
        desktop_cfg = root / 'farmbot_desktop.json'
        if py_info.get('ok') or not desktop_cfg.exists():
            desktop_cfg.write_text(json.dumps({'python': python_exe}, indent=2), encoding='utf-8')
    except OSError:
        pass

    try:
        window = Shell(root, python_exe, port=args.port, hidden=args.hidden)
    except Exception as exc:
        QMessageBox.critical(None, 'Cannot launch FarmBot 5', str(exc))
        return 1

    if not args.hidden:
        window.show()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
