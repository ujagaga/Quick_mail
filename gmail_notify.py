#!/usr/bin/env python3
"""Tray icon that polls Gmail for unread inbox mail and shows desktop notifications."""
import os
import queue
import signal
import subprocess
import sys
import threading
import webbrowser
from email.utils import parseaddr

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as AppIndicator, GLib, Gtk

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

HERE = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRETS_FILE = os.path.join(HERE, "client_secret.json")
TOKEN_FILE = os.path.join(HERE, "token.json")
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]  # modify: mark as read
POLL_SECONDS = 60
MAX_POPUPS = 3  # more new messages than this get one summary popup
MAX_LISTED = 20  # newest unread conversations shown in the window and submenus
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
                    title, GLib.markup_escape_text(body)])


class MailWindow(Gtk.Window):
    """Window opened from the menu; stays open across clicks, unlike the menu."""

    def __init__(self, act):
        super().__init__(title="Gmail")
        self.act = act
        self.set_default_size(450, 500)
        self.connect("delete-event", lambda *_: self.hide_on_delete())  # keep for reuse
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, border_width=6)
        self.lists = []
        for title, trash in (("Mark as read", False), ("Delete", True)):
            label = Gtk.Label(xalign=0)
            label.set_markup(f"<b>{title}</b>")
            box.pack_start(label, False, False, 0)
            lb = Gtk.ListBox()
            lb.connect("row-activated", lambda _lb, row, t=trash: self.clicked(row, t))
            scrolled = Gtk.ScrolledWindow()
            scrolled.add(lb)
            box.pack_start(scrolled, True, True, 0)
            self.lists.append(lb)
        self.add(box)

    def set_mails(self, mails):
        for lb in self.lists:
            for row in lb.get_children():
                lb.remove(row)
            for thread_id, text in mails:
                row = Gtk.ListBoxRow()
                row.thread_id = thread_id
                row.add(Gtk.Label(label=text, xalign=0))
                lb.add(row)
            lb.show_all()

    def clicked(self, row, trash):
        thread_id = row.thread_id
        for lb in self.lists:  # drop it from both lists now; the recheck confirms
            for r in lb.get_children():
                if r.thread_id == thread_id:
                    lb.remove(r)
        self.act(thread_id, trash)


class App:
    def __init__(self):
        self.service = None
        self.seen = None  # unread ids already reported; None until first check
        self.headers = {}  # msg id -> (subject, sender) for unread inbox mail
        self.busy = False
        self.api_lock = threading.Lock()  # httplib2 under self.service is not thread-safe
        self.actions = queue.Queue()  # (thread_id, trash) clicks, run in order by one worker
        threading.Thread(target=self.run_actions, daemon=True).start()
        self.window = MailWindow(self.act)

        self.indicator = AppIndicator.Indicator.new(
            "gmail-notify", "mail-read", AppIndicator.IndicatorCategory.COMMUNICATIONS)
        self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        menu = Gtk.Menu()
        self.mail_items = []
        for label, icon in (("Show emails…", None), ("Mark as read", "mail-mark-read"),
                            ("Delete", "edit-delete")):
            item = Gtk.ImageMenuItem(label=label)
            if icon:
                item.set_image(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.MENU))
                item.set_always_show_image(True)
                item.set_submenu(Gtk.Menu())
            menu.append(item)
            self.mail_items.append(item)
        self.mail_items[0].connect("activate", lambda _item: self.window.present())
        for label, handler in (("Open Gmail", lambda: webbrowser.open(GMAIL_URL)),
                               ("Check now", self.check),
                               ("Quit", Gtk.main_quit)):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _item, h=handler: h())
            menu.append(item)
        menu.show_all()
        for item in self.mail_items:
            item.hide()
        self.indicator.set_menu(menu)

        self.check()
        GLib.timeout_add_seconds(POLL_SECONDS, self.check)

    def check(self):
        if not self.busy:
            self.busy = True
            threading.Thread(target=self.poll, daemon=True).start()
        return True  # keep the timer running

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
            GLib.idle_add(self.show, "mail-unread" if unread else "mail-read",
                          str(unread) if unread else "")
            GLib.idle_add(self.show_mails, [(thread_of[i], self.headers[i]) for i in listed])
        except Exception as e:  # network/auth failures: show warning, retry next poll
            print(f"gmail-notify: {e}", file=sys.stderr)
            if isinstance(e, RefreshError):
                self.service = None  # next poll re-runs the browser login
            GLib.idle_add(self.show, "dialog-warning", "")
        finally:
            self.api_lock.release()
            self.busy = False

    def show(self, icon, label):
        self.indicator.set_icon_full(icon, label or "Gmail")
        self.indicator.set_label(label, "999")

    def show_mails(self, mails):
        if self.actions.unfinished_tasks:  # stale: would bring back mail still queued
            return
        texts = [(i, f"{subject} — {parseaddr(sender)[0] or sender}") for i, (subject, sender) in mails]
        self.window.set_mails(texts)
        for menu_item, trash in ((self.mail_items[1], False), (self.mail_items[2], True)):
            submenu = Gtk.Menu()
            for thread_id, text in texts:
                item = Gtk.MenuItem(label=text)
                item.connect("activate", lambda _item, i=thread_id, t=trash: self.act(i, t))
                submenu.append(item)
            submenu.show_all()
            menu_item.set_submenu(submenu)
        for item in self.mail_items:
            item.set_visible(bool(mails))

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
                GLib.idle_add(lambda: self.check() and False)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app = App()
    Gtk.main()
