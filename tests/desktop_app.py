import os
import tkinter as tk

FONT = ('DejaVu Sans', 16)

root = tk.Tk()
root.title('Contact book')
root.geometry('640x360+60+60')

tk.Label(root, text='Name:', font=FONT).grid(row=0, column=0, padx=18, pady=16, sticky='e')
name = tk.Entry(root, font=FONT, width=26)
name.grid(row=0, column=1, padx=18, pady=16, sticky='w')
tk.Label(root, text='Email:', font=FONT).grid(row=1, column=0, padx=18, pady=16, sticky='e')
email = tk.Entry(root, font=FONT, width=26)
email.grid(row=1, column=1, padx=18, pady=16, sticky='w')
status = tk.Label(root, text='', font=FONT, fg='#13795b')
status.grid(row=2, column=0, columnspan=2, pady=8)


def save() -> None:
    status.config(text='Saved.')


def clear() -> None:
    name.delete(0, 'end')
    email.delete(0, 'end')
    status.config(text='')


def show_help() -> None:
    os._exit(3)


buttons = tk.Frame(root)
buttons.grid(row=3, column=0, columnspan=2, pady=18)
for label, action in (('Save', save), ('Clear', clear), ('Help', show_help)):
    tk.Button(buttons, text=label, font=FONT, width=7, command=action).pack(side='left', padx=26)

root.mainloop()
