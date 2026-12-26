"""A small desktop app with known faults, for the tests of the desktop QA engineer.

It is a contact book: a Name field, an Email field and three buttons. Two faults are put
in on purpose:

1. "Save" does not check the form: with every field empty, or with a wrong email, it shows
   "Saved." and no error (two bugs for QA Bot).
2. "Help" makes the app stop at once, like a crash.

Everything else works: the window has a title, fits the screen, keeps running, "Clear"
works, and the close button closes it. QA Bot must find exactly these faults.
Run it in the Linux test machine (it needs Tk): python3 desktop_app.py
"""

import os
import tkinter as tk

FONT = ("DejaVu Sans", 16)

root = tk.Tk()
root.title("Contact book")
root.geometry("640x360+60+60")

tk.Label(root, text="Name:", font=FONT).grid(row=0, column=0, padx=18, pady=16, sticky="e")
name = tk.Entry(root, font=FONT, width=26)
name.grid(row=0, column=1, padx=18, pady=16, sticky="w")
tk.Label(root, text="Email:", font=FONT).grid(row=1, column=0, padx=18, pady=16, sticky="e")
email = tk.Entry(root, font=FONT, width=26)
email.grid(row=1, column=1, padx=18, pady=16, sticky="w")
status = tk.Label(root, text="", font=FONT, fg="#13795b")
status.grid(row=2, column=0, columnspan=2, pady=8)


def save() -> None:
    status.config(text="Saved.")  # fault 1: the empty fields are not checked


def clear() -> None:
    name.delete(0, "end")
    email.delete(0, "end")
    status.config(text="")


def show_help() -> None:
    os._exit(3)  # fault 2: the app stops at once


buttons = tk.Frame(root)
buttons.grid(row=3, column=0, columnspan=2, pady=18)
for label, action in (("Save", save), ("Clear", clear), ("Help", show_help)):
    tk.Button(buttons, text=label, font=FONT, width=7, command=action).pack(side="left", padx=26)

root.mainloop()
