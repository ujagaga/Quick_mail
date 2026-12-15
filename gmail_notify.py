#!/usr/bin/env python3
"""Tray icon that polls Gmail for unread inbox mail and shows desktop notifications."""
import html
import os
import signal
import subprocess
import sys
import threading
import webbrowser
from email.utils import parseaddr

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPainter
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

HERE = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRETS_FILE = os.path.join(HERE, "client_secret.json")
TOKEN_FILE = os.path.join(HERE, "token.json")
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]  # modify: mark as read
POLL_SECONDS = 60
MAX_POPUPS = 3  # more new messages than this get one summary popup
MAX_LISTED = 20  # newest unread messages shown in the "New emails" submenu
GMAIL_URL = "https://mail.google.com/"


def get_credentials():
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE)
        if not creds.has_scopes(SCOPES):
            creds = None  # token from an older scope set: log in again
        elif not creds.valid:
            try:
                creds.refresh(Request())
            except RefreshError:
                creds = None
    if creds is None:
        flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS_FILE, SCOPES)
        creds = flow.run_local_server(port=0)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())
    return creds


def notify(title, body=""):
    subprocess.run(["notify-send", "-a", "Gmail", "-i", "mail-unread",
                    title, html.escape(body)])


class App(QObject):
    # poll() runs in a worker thread; signals deliver its results on the GUI thread
    status = Signal(str, str)
    mails = Signal(list)
    recheck = Signal()

    def __init__(self):
        super().__init__()
        self.service = None
        self.seen = None  # unread ids already reported; None until first check
        self.headers = {}  # msg id -> (subject, sender) for unread inbox mail
        self.busy = False

        self.menu = QMenu()
        self.mail_menu = self.menu.addMenu("New emails")
        self.mail_menu.setToolTipsVisible(True)
        self.mail_menu.menuAction().setVisible(False)
        self.menu.addAction("Open Gmail", lambda: webbrowser.open(GMAIL_URL))
        self.menu.addAction("Check now", self.check)
        self.menu.addAction("Quit", QApplication.quit)
        self.tray = QSystemTrayIcon()
        self.tray.setContextMenu(self.menu)
        self.status.connect(self.show)
        self.mails.connect(self.show_mails)
        self.recheck.connect(self.check)
        self.show("mail-read", "")
        self.tray.show()

        self.check()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check)
        self.timer.start(POLL_SECONDS * 1000)

    def check(self):
        if not self.busy:
            self.busy = True
            threading.Thread(target=self.poll, daemon=True).start()

    def poll(self):
        try:
            if self.service is None:
                self.service = build("gmail", "v1", credentials=get_credentials(),
                                     cache_discovery=False)
            users = self.service.users()
            unread = users.labels().get(userId="me", id="INBOX").execute()["messagesUnread"]
            id_list = [m["id"] for m in users.messages().list(
                userId="me", q="is:unread in:inbox").execute().get("messages", [])]
            ids = set(id_list)
            listed = id_list[:MAX_LISTED]
            new = set() if self.seen is None else ids - self.seen
            popups = [i for i in new if i not in listed] if len(new) <= MAX_POPUPS else []
            for msg_id in listed + popups:
                if msg_id not in self.headers:
                    msg = users.messages().get(userId="me", id=msg_id, format="metadata",
                                               metadataHeaders=["From", "Subject"]).execute()
                    headers = {h["name"]: h["value"] for h in msg["payload"]["headers"]}
                    self.headers[msg_id] = (headers.get("Subject", "(no subject)"),
                                            headers.get("From", ""))
            self.headers = {i: h for i, h in self.headers.items() if i in ids}

            if self.seen is None:
                if unread:
                    notify(f"{unread} unread message(s)")
            else:
                if len(new) > MAX_POPUPS:
                    notify(f"{len(new)} new messages")
                else:
                    for msg_id in new:
                        notify(*self.headers[msg_id])
            self.seen = ids
            self.status.emit("mail-unread" if unread else "mail-read",
                             str(unread) if unread else "")
            self.mails.emit([(i, self.headers[i]) for i in listed])
        except Exception as e:  # network/auth failures: show warning, retry next poll
            print(f"gmail-notify: {e}", file=sys.stderr)
            if isinstance(e, RefreshError):
                self.service = None  # next poll re-runs the browser login
            self.status.emit("dialog-warning", "")
        finally:
            self.busy = False

    def show(self, icon, label):
        pixmap = QIcon.fromTheme(icon).pixmap(64)
        if label:  # Qt tray icons have no text label, so draw the count onto the icon
            painter = QPainter(pixmap)
            font = painter.font()
            font.setBold(True)
            font.setPixelSize(32)
            painter.setFont(font)
            painter.setPen(Qt.GlobalColor.red)
            painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom, label)
            painter.end()
        self.tray.setIcon(QIcon(pixmap))
        self.tray.setToolTip(f"Gmail: {label} unread" if label else "Gmail")

    def show_mails(self, mails):
        self.mail_menu.clear()
        for msg_id, (subject, sender) in mails:
            text = f"{subject} — {parseaddr(sender)[0] or sender}".replace("&", "&&")  # & marks shortcuts
            action = self.mail_menu.addAction(QIcon.fromTheme("mail-mark-read"), text)
            action.setToolTip("Mark as read")
            action.triggered.connect(lambda _checked=False, i=msg_id: self.mark_read(i))
        self.mail_menu.menuAction().setVisible(bool(mails))

    def mark_read(self, msg_id):
        def run():
            try:
                self.service.users().messages().modify(
                    userId="me", id=msg_id, body={"removeLabelIds": ["UNREAD"]}).execute()
            except Exception as e:
                print(f"gmail-notify: {e}", file=sys.stderr)
            self.recheck.emit()
        threading.Thread(target=run, daemon=True).start()


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    qt_app = QApplication(sys.argv)
    qt_app.setQuitOnLastWindowClosed(False)
    app = App()
    sys.exit(qt_app.exec())
