"""What each task asks, the steps a sensible agent takes, and how the server's log proves it was done.

``turns`` is the plan for the stand-in model. Each turn holds the steps an agent can decide on from what it has read so
far, so a tool that can take several steps in one call may. A step is (action, role, name, value); role and name are
matched against what the tool printed, so a control that a tool does not show cannot be used."""

import re
from dataclasses import dataclass, field

from site_pages import STOCK

FILE_TEXT = "quarterly numbers"


@dataclass
class Task:
    name: str
    page: str
    ask: str
    turns: list
    passed: object
    answer: str = field(default="")


def once(kind, **expected):
    def check(log, answer):
        hits = [data for what, data in log if what == kind]
        return len(hits) == 1 and len(log) == 1 and all(hits[0].get(k) == v for k, v in expected.items())
    return check


CHEAP = sum(1 for _, price, stock in STOCK if stock and price < 20)

TASKS = [
    Task("signup", "signup", "Create an account for Mira Vogt, mira@example.com, company Nordlicht, in Switzerland, "
         "starting 1 March 2027, and agree to the terms.",
         [[("type", "textbox", "Full name", "Mira Vogt"), ("type", "textbox", "Work email", "mira@example.com"),
           ("type", "textbox", "Company", "Nordlicht"), ("select", "combobox", "Country", "Switzerland"),
           ("date", "", "Start date", "2027-03-01"), ("click", "checkbox", "I agree to the terms", None),
           ("click", "button", "Create account", None)]],
         once("signup", name="Mira Vogt", email="mira@example.com", company="Nordlicht", country="ch",
              start="2027-03-01", terms="on")),
    Task("autocomplete", "search", "Fly to Zurich: pick it from the suggestions.",
         [[("type", "combobox", "To", "Zu")], [("click", "option", "Zurich", None)]], once("city", city="Zurich")),
    Task("long-table", "table", "Approve invoice INV-0317.",
         [[("click", "button", "Approve INV-0317", None)]], once("approve", n=317)),
    Task("shop-count", "shop", "How many items on all three pages of the shop are in stock and cost less than $20?",
         [[("read",)], [("click", "link", "Next page", None), ("read",)], [("click", "link", "Next page", None), ("read",)]],
         lambda log, answer: answer == str(CHEAP), "count"),
    Task("shadow", "shadow", "Turn on the weekly report.",
         [[("click", "button", "Turn on weekly report", None)]], once("report")),
    Task("cookie-wall", "banner", "Subscribe to the newsletter. Reject cookies.",
         [[("click", "button", "Reject all", None), ("click", "button", "Subscribe", None)]], once("subscribe")),
    Task("confirm", "confirm", "Delete Project Alpha.",
         [[("accept", "button", "Delete project", None)]], once("delete")),
    Task("upload", "upload", "Attach the file {file}.",
         [[("upload", "button", "Choose file", None)]], once("upload", text=FILE_TEXT)),
    Task("drag", "board", "Move the card Write report to Done.",
         [[("drag", "button", "Write report", "Done")]], once("moved")),
    Task("feed", "feed", "Like post 75.",
         [[("scroll_to", "button", "Like post 75", None)], [("click", "button", "Like post 75", None)]], once("like", n=75)),
    Task("new-tab", "popup", "Open the annual report and sign it.",
         [[("click", "link", "Open the annual report", None)], [("click", "button", "Sign report", None)]], once("signed")),
    Task("late", "late", "Export the data and confirm it.",
         [[("click", "button", "Start export", None), ("wait", "button", "Confirm export", None)],
          [("click", "button", "Confirm export", None)]], once("export")),
    Task("editor", "editor", "Replace the note's text with: Call Mira at 10. Save it.",
         [[("type", "textbox", "Note text", "Call Mira at 10"), ("click", "button", "Save note", None)]],
         once("note", text="Call Mira at 10")),
    Task("hover-menu", "menu", "Archive the folder with the Actions menu.",
         [[("hover", "button", "Actions", None)], [("click", "menuitem", "Archive folder", None)]], once("archive")),
    Task("iframe", "frame", "Use the voucher SPRING in the checkout.",
         [[("type", "textbox", "Voucher code", "SPRING"), ("click", "button", "Use voucher", None)]],
         once("voucher", code="SPRING")),
]


def count_cheap(text):
    """Counts the rows of the shop in any of the forms a tool prints them, each item once."""
    rows = {}
    for name, price, stock in re.findall(r"(Item \d+)\D{1,60}?\$(\d+)\D{0,60}?(\d+|Sold out)", re.sub(r"\[ref=\w+\]|\[\d+\]", "", text)):
        rows[name] = stock != "Sold out" and int(price) < 20
    return rows
