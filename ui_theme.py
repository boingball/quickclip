"""QuickClip light and dark Tk/ttk colours."""
import tkinter as tk
from tkinter import ttk


DARK = {"bg": "#20242d", "surface": "#2c3240", "field": "#171b24", "fg": "#edf1f7",
        "muted": "#c4cfdf", "select": "#3779c4", "border": "#4b566a"}
LIGHT = {"bg": "#f3f4f6", "surface": "#ffffff", "field": "#ffffff", "fg": "#18202d",
         "muted": "#465165", "select": "#3376c1", "border": "#b9c2cf"}


def apply_theme(root, dark, light_theme=None):
    """Apply a readable palette to existing and future Tk windows."""
    colors = DARK if dark else LIGHT
    root.quickclip_dark = dark
    style = ttk.Style(root)
    if dark:
        style.theme_use("clam")
    elif light_theme in style.theme_names():
        style.theme_use(light_theme)
    else:
        style.theme_use("clam")
    style.configure(".", background=colors["bg"], foreground=colors["fg"])
    style.configure("TFrame", background=colors["bg"])
    style.configure("TLabel", background=colors["bg"], foreground=colors["fg"])
    style.configure("TLabelframe", background=colors["bg"], bordercolor=colors["border"])
    style.configure("TLabelframe.Label", background=colors["bg"], foreground=colors["fg"])
    style.configure("TButton", background=colors["surface"], foreground=colors["fg"])
    style.map("TButton", background=[("active", colors["select"]), ("disabled", colors["bg"])],
              foreground=[("disabled", colors["muted"])])
    for widget in ("TEntry", "TCombobox", "TSpinbox"):
        style.configure(widget, fieldbackground=colors["field"], background=colors["surface"],
                        foreground=colors["fg"], arrowcolor=colors["fg"])
        style.map(widget, fieldbackground=[("readonly", colors["field"]), ("disabled", colors["bg"])],
                  foreground=[("readonly", colors["fg"]), ("disabled", colors["muted"])])
    for widget in ("TCheckbutton", "TRadiobutton"):
        style.configure(widget, background=colors["bg"], foreground=colors["fg"])
        style.map(widget, background=[("active", colors["bg"])], foreground=[("disabled", colors["muted"])])
    style.configure("Treeview", background=colors["field"], fieldbackground=colors["field"],
                    foreground=colors["fg"])
    style.map("Treeview", background=[("selected", colors["select"])],
              foreground=[("selected", "#ffffff")])
    style.configure("Treeview.Heading", background=colors["surface"], foreground=colors["fg"])
    style.map("Treeview.Heading", background=[("active", colors["select"])])
    style.configure("TScrollbar", background=colors["surface"], troughcolor=colors["bg"],
                    arrowcolor=colors["fg"])
    root.configure(background=colors["bg"])
    root.option_add("*Menu.background", colors["surface"])
    root.option_add("*Menu.foreground", colors["fg"])
    root.option_add("*Menu.activeBackground", colors["select"])
    root.option_add("*Menu.activeForeground", "#ffffff")
    root.option_add("*Menubutton.background", colors["surface"])
    root.option_add("*Menubutton.foreground", colors["fg"])
    root.option_add("*Menubutton.activeBackground", colors["select"])
    root.option_add("*Menubutton.activeForeground", "#ffffff")
    root.option_add("*Text.background", colors["field"])
    root.option_add("*Text.foreground", colors["fg"])
    root.option_add("*Text.insertBackground", colors["fg"])
    root.option_add("*Listbox.background", colors["field"])
    root.option_add("*Listbox.foreground", colors["fg"])
    root.option_add("*Listbox.selectBackground", colors["select"])
    root.option_add("*Listbox.selectForeground", "#ffffff")
    recolor_tk_children(root, colors)


def recolor_tk_children(widget, colors):
    for child in widget.winfo_children():
        try:
            if isinstance(child, tk.Menu):
                child.configure(background=colors["surface"], foreground=colors["fg"],
                                activebackground=colors["select"], activeforeground="#ffffff")
            elif isinstance(child, tk.Menubutton):
                child.configure(background=colors["surface"], foreground=colors["fg"],
                                activebackground=colors["select"], activeforeground="#ffffff")
            elif isinstance(child, tk.Text):
                child.configure(background=colors["field"], foreground=colors["fg"],
                                insertbackground=colors["fg"])
            elif isinstance(child, tk.Listbox):
                child.configure(background=colors["field"], foreground=colors["fg"],
                                selectbackground=colors["select"], selectforeground="#ffffff")
            elif isinstance(child, tk.Canvas) and child.cget("background") != "black":
                child.configure(background=colors["bg"])
            elif isinstance(child, tk.Toplevel):
                child.configure(background=colors["bg"])
        except tk.TclError:
            pass
        recolor_tk_children(child, colors)
