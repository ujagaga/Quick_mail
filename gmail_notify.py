#!/usr/bin/env python3
"""Tray icon that polls Gmail for unread inbox mail and shows desktop notifications."""
import html
import os
import queue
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
from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QIcon, QPainter
from PySide6.QtWidgets import (QApplication, QLabel, QListWidget, QListWidgetItem, QMenu,
                               QSystemTrayIcon, QVBoxLayout, QWidget)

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


class MailPopup(QWidget):
    """Window opened by left-clicking the tray icon; stays open across clicks, unlike the menu."""

    def __init__(self, act):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        self.act = act
        layout = QVBoxLayout(self)
        self.lists = []
        for title, trash in (("Mark as read", False), ("Delete", True)):
            layout.addWidget(QLabel(f"<b>{title}</b>"))
            lw = QListWidget()
            lw.itemClicked.connect(lambda item, t=trash: self.clicked(item, t))
            layout.addWidget(lw)
            self.lists.append(lw)
        self.resize(450, 500)

    def set_mails(self, mails):
        for lw in self.lists:
            lw.clear()
            for msg_id, text in mails:
                item = QListWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, msg_id)
                lw.addItem(item)

    def clicked(self, item, trash):
        msg_id = item.data(Qt.ItemDataRole.UserRole)
        for lw in self.lists:  # drop it from both lists now; the recheck confirms
            for row in range(lw.count()):
                if lw.item(row).data(Qt.ItemDataRole.UserRole) == msg_id:
                    lw.takeItem(row)
                    break
        self.act(msg_id, trash)

    def changeEvent(self, event):  # close when focus moves elsewhere
        if event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            self.hide()
        super().changeEvent(event)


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
        self.api_lock = threading.Lock()  # httplib2 under self.service is not thread-safe
        self.actions = queue.Queue()  # (msg_id, trash) clicks, run in order by one worker
        threading.Thread(target=self.run_actions, daemon=True).start()

        self.menu = QMenu()
        self.read_menu = self.menu.addMenu(QIcon.fromTheme("mail-mark-read"), "Mark as read")
        self.delete_menu = self.menu.addMenu(QIcon.fromTheme("edit-delete"), "Delete")
        for m in (self.read_menu, self.delete_menu):
            m.menuAction().setVisible(False)
        self.menu.addAction("Open Gmail", lambda: webbrowser.open(GMAIL_URL))
        self.menu.addAction("Check now", self.check)
        self.menu.addAction("Quit", QApplication.quit)
        self.tray = QSystemTrayIcon()
        self.tray.setContextMenu(self.menu)
        self.popup = MailPopup(self.act)
        self.tray.activated.connect(self.tray_clicked)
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
        self.api_lock.acquire()
        try:
            if self.service is None:
                self.service = build("gmail", "v1", credentials=get_credentials(),
                                     cache_discovery=False)
            users = self.service.users()
            unread = users.labels().get(userId="me", id="INBOX").execute()["threadsUnread"]
            msgs = users.messages().list(
                userId="me", q="is:unread in:inbox").execute().get("messages", [])
            ids = {m["id"] for m in msgs}
            thread_of = {m["id"]: m["threadId"] for m in msgs}
            newest = {}  # thread id -> its newest unread message id (list is newest first)
            for m in msgs:
                newest.setdefault(m["threadId"], m["id"])
            listed = list(newest.values())[:MAX_LISTED]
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
                    notify(f"{unread} unread conversation(s)")
            else:
                if len(new) > MAX_POPUPS:
                    notify(f"{len(new)} new messages")
                else:
                    for msg_id in new:
                        notify(*self.headers[msg_id])
            self.seen = ids
            self.status.emit("mail-unread" if unread else "mail-read",
                             str(unread) if unread else "")
            self.mails.emit([(thread_of[i], self.headers[i]) for i in listed])
        except Exception as e:  # network/auth failures: show warning, retry next poll
            print(f"gmail-notify: {e}", file=sys.stderr)
            if isinstance(e, RefreshError):
                self.service = None  # next poll re-runs the browser login
            self.status.emit("dialog-warning", "")
        finally:
            self.api_lock.release()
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
        if self.actions.unfinished_tasks:  # stale: would bring back mail still queued
            return
        texts = [(i, f"{subject} — {parseaddr(sender)[0] or sender}") for i, (subject, sender) in mails]
        self.popup.set_mails(texts)
        for menu, trash in ((self.read_menu, False), (self.delete_menu, True)):
            menu.clear()
            for msg_id, text in texts:
                menu.addAction(text.replace("&", "&&"),  # & marks shortcuts
                               lambda _checked=False, i=msg_id, t=trash: self.act(i, t))
            menu.menuAction().setVisible(bool(mails))

    def tray_clicked(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:  # left click
            self.popup.show()
            self.popup.activateWindow()

    def act(self, thread_id, trash=False):  # mark conversation as read, or move it to Trash
        self.actions.put((thread_id, trash))

    def run_actions(self):
        while True:
            thread_id, trash = self.actions.get()
            with self.api_lock:
                try:
                    threads = self.service.users().threads()
                    if trash:
                        threads.trash(userId="me", id=thread_id).execute()
                    else:
                        threads.modify(userId="me", id=thread_id,
                                       body={"removeLabelIds": ["UNREAD"]}).execute()
                except Exception as e:
                    print(f"gmail-notify: {e}", file=sys.stderr)
            self.actions.task_done()
            if not self.actions.unfinished_tasks:  # queue drained: refresh once
                self.recheck.emit()


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    qt_app = QApplication(sys.argv)
    qt_app.setQuitOnLastWindowClosed(False)
    app = App()
    sys.exit(qt_app.exec())
