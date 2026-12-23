"""Transient floating image callout (the WITNESS headshot skull) over the game.

Launched as its own process by main.py so it never blocks the capture loop:
    pythonw overlay.py "C:\\path\\witness_headshot.png" 1400 1.0 120 top-right 40
    args: image  duration_ms  alpha  size_px(height)  position  margin_px

The image floats with a transparent background (no visible box). On Windows it
is also click-through and non-activating (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)
so it can NEVER steal focus or eat a click mid-fight. Needs the game in
borderless windowed (same as the screen-capture method).
"""

import os
import sys
import tkinter as tk

# A color that does NOT appear in the skull art (it's yellow + white). Areas of
# this color are made fully see-through, so the skull floats.
MAGIC = "#010101"


def scaled_image_path(image_path, size):
    """Return a path to a version of the image resized to `size` px tall.
    Uses Pillow (present via easyocr); caches per size next to the original.
    Falls back to the original if Pillow isn't available."""
    if size <= 0:
        return image_path
    cache = f"{image_path}.{size}.png"
    if os.path.exists(cache):
        return cache
    try:
        from PIL import Image
        im = Image.open(image_path).convert("RGBA")
        w = max(1, round(im.width * size / im.height))
        im.resize((w, size), Image.LANCZOS).save(cache)
        return cache
    except Exception:
        return image_path


def place(position, sw, sh, w, h, m):
    position = (position or "top-right").lower().strip()
    # custom:fx,fy -> fx,fy are fractions (0-1) of the screen for the image CENTER
    if position.startswith("custom:"):
        try:
            fx, fy = (float(v) for v in position.split(":", 1)[1].split(","))
            return int(sw * fx - w / 2), int(sh * fy - h / 2)
        except Exception:
            pass
    xmid, ymid = (sw - w) // 2, (sh - h) // 2
    coords = {
        "top-left": (m, m),
        "top-right": (sw - w - m, m),
        "top-center": (xmid, m),
        "bottom-left": (m, sh - h - m),
        "bottom-right": (sw - w - m, sh - h - m),
        "bottom-center": (xmid, sh - h - m),
        "center": (xmid, ymid),
        "left": (m, ymid),
        "right": (sw - w - m, ymid),
    }
    return coords.get(position, (sw - w - m, m))


# --- the status card ---------------------------------------------------------
# Copies the look of Stan's volume pop-up (measured off a screenshot of it): a
# dark card, a white line icon, a title over a grey line, and a bar. The bar's
# colour says how it's going; on the "ask" card it runs down as time runs out.
CARD_W, CARD_H = 380, 104
CARD_BG, CARD_EDGE, CARD_TRACK = "#1c1c1d", "#3b3b3b", "#3d3d41"
CARD_TITLE, CARD_SUB = "#f5f5f5", "#a7a7ac"
CARD_BAR = {"ok": "#4ac779", "rec": "#4ac779", "ask": "#4ac779",
            "off": "#8a8a90", "warn": "#ff8a4c"}
CARD_CLICKED = 10                   # exit code: the ask card was clicked


def _card_window_style(root, clickable):
    """Never takes focus, never in the taskbar, click-through unless it is the
    ask card, and left out of screen captures so it isn't in the footage."""
    try:
        import ctypes
        u = ctypes.windll.user32
        hwnd = u.GetParent(root.winfo_id())
        style = u.GetWindowLongW(hwnd, -20)
        style |= 0x08000000 | 0x80 | 0x80000    # NOACTIVATE | TOOLWINDOW | LAYERED
        if not clickable:
            style |= 0x20                       # TRANSPARENT
        u.SetWindowLongW(hwnd, -20, style)
        u.SetWindowDisplayAffinity(hwnd, 0x11)  # WDA_EXCLUDEFROMCAPTURE
    except Exception:
        pass        # not Windows, or Windows older than 10 2004: still shows


def card_image(kind, w, h, scale):
    """The card and its icon, drawn at 4x and scaled down for smooth edges."""
    from PIL import Image, ImageDraw
    k = 4
    im = Image.new("RGB", (w * k, h * k), MAGIC)
    d = ImageDraw.Draw(im)
    u = scale * k                               # one design pixel
    d.rounded_rectangle((0, 0, w * k - 1, h * k - 1), 7 * u, fill=CARD_BG,
                        outline=CARD_EDGE, width=max(1, round(u)))
    x, y, r, pen = 46 * u, 45 * u, 17 * u, max(1, round(2.6 * u))
    white = CARD_TITLE

    def path(*points):
        pts = [(x + px * r, y + py * r) for px, py in points]
        d.line(pts, fill=white, width=pen, joint="curve")
        for px, py in pts:                      # round ends and corners
            d.ellipse((px - pen / 2, py - pen / 2, px + pen / 2, py + pen / 2), fill=white)
    if kind == "warn":
        path((0, -.92), (1, .82), (-1, .82), (0, -.92))
        path((0, -.28), (0, .2))
        path((0, .5), (0, .51))
    else:
        d.ellipse((x - r, y - r, x + r, y + r), outline=white, width=pen)
        if kind == "rec":
            q = .42 * r
            d.ellipse((x - q, y - q, x + q, y + q), fill=white)
        elif kind == "off":
            path((-.26, -.36), (-.26, .36))
            path((.26, -.36), (.26, .36))
        elif kind == "ask":
            path((-.24, -.42), (.48, 0), (-.24, .42), (-.24, -.42))
        else:
            path((-.42, .04), (-.1, .36), (.46, -.3))
    return im.resize((w, h), Image.LANCZOS)


def status_card(text, kind="ok", ms=2400, position="top-center"):
    """Show "Title|second line". Returns True when an "ask" card was clicked."""
    title, _, sub = text.partition("|")
    try:
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()     # sharp text at 4K scaling
    except Exception:
        pass
    root = tk.Tk()
    root.withdraw()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=MAGIC)
    try:
        root.attributes("-transparentcolor", MAGIC)
    except tk.TclError:
        pass
    from tkinter import font as tkfont
    scale = root.winfo_fpixels("1i") / 96.0
    big = tkfont.Font(family="Segoe UI Semibold", size=20)
    small = tkfont.Font(family="Segoe UI", size=13)
    left = round(88 * scale)
    w = max(round(CARD_W * scale),
            left + max(big.measure(title), small.measure(sub)) + round(24 * scale))
    h = round(CARD_H * scale)
    c = tk.Canvas(root, width=w, height=h, bg=MAGIC, highlightthickness=0, bd=0)
    c.pack()
    try:
        from PIL import ImageTk
        root._card = ImageTk.PhotoImage(card_image(kind, w, h, scale))
        c.create_image(0, 0, image=root._card, anchor="nw")
    except Exception:                 # no Pillow: a plain card still says it
        c.create_rectangle(0, 0, w - 1, h - 1, fill=CARD_BG, outline=CARD_EDGE)
    c.create_text(left, round(33 * scale), text=title, fill=CARD_TITLE, font=big,
                  anchor="w")
    c.create_text(left, round(63 * scale), text=sub, fill=CARD_SUB, font=small,
                  anchor="w")
    bar = (left, round(82 * scale), w - round(24 * scale), round(89 * scale))
    c.create_rectangle(*bar, fill=CARD_TRACK, width=0)
    fill = c.create_rectangle(*bar, fill=CARD_BAR.get(kind, CARD_BAR["ok"]), width=0)
    x, y = place(position, root.winfo_screenwidth(), root.winfo_screenheight(),
                 w, h, round(28 * scale))
    root.geometry(f"{w}x{h}+{x}+{y}")
    clicked = []
    ask = kind == "ask"
    if ask:
        c.configure(cursor="hand2")
        c.bind("<Button-1>", lambda e: (clicked.append(1), root.destroy()))
    root.update_idletasks()
    _card_window_style(root, ask)
    root.attributes("-alpha", 0.96)
    root.deiconify()
    hold = max(200, int(ms) - 400)

    def drain(left_ms):
        c.coords(fill, bar[0], bar[1],
                 bar[0] + (bar[2] - bar[0]) * max(0, left_ms) / hold, bar[3])
        if left_ms > 0:
            root.after(100, drain, left_ms - 100)
    if ask:
        drain(hold)

    def fade(a=0.96):
        a -= 0.07
        if a <= 0.05:
            root.destroy()
            return
        root.attributes("-alpha", a)
        root.after(30, fade, a)
    root.after(hold, fade)
    root.mainloop()
    return bool(clicked)


def main():
    if len(sys.argv) < 2:
        return
    if sys.argv[1] == "--status":
        # overlay.py --status "Title|second line" [kind duration position]
        a = sys.argv[2:] + [None] * 4
        if a[0] and status_card(a[0], a[1] or "ok", int(a[2] or 2400),
                                a[3] or "top-center"):
            sys.exit(CARD_CLICKED)
        return
    # Two modes:
    #   image:  overlay.py <image.png> [duration alpha size position margin]
    #   text:   overlay.py --text "DOUBLE KILL" [duration alpha size position
    #           margin color rise]   (size = font px, rise 0/1)
    text_mode = sys.argv[1] == "--text"
    if text_mode:
        text = sys.argv[2] if len(sys.argv) > 2 else ""
        argv = sys.argv[2:]
    else:
        image_path = sys.argv[1]
        argv = sys.argv[1:]
    duration = int(argv[1]) if len(argv) > 1 else 1400
    alpha = float(argv[2]) if len(argv) > 2 else 1.0
    size = int(argv[3]) if len(argv) > 3 else 120
    position = argv[4] if len(argv) > 4 else "top-right"
    margin = int(argv[5]) if len(argv) > 5 else 40
    color = argv[6] if len(argv) > 6 else "#9c58da"
    rise_on = (argv[7] != "0") if len(argv) > 7 else True

    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=MAGIC)
    try:
        root.attributes("-transparentcolor", MAGIC)  # transparent background
    except tk.TclError:
        pass
    try:
        root.attributes("-alpha", alpha)
    except tk.TclError:
        pass

    if text_mode:
        if not text:
            return
        lbl = tk.Label(root, text=text, bg=MAGIC, fg=color,
                       font=("Arial Black", max(10, int(size * 0.75)), "bold"))
        lbl.pack()
        root.update_idletasks()
        w, h = lbl.winfo_reqwidth(), lbl.winfo_reqheight()
    else:
        path = scaled_image_path(image_path, size)
        try:
            img = tk.PhotoImage(file=path)     # Tk 8.6+ reads PNG
        except Exception:
            return
        w, h = img.width(), img.height()
        lbl = tk.Label(root, image=img, borderwidth=0, highlightthickness=0, bg=MAGIC)
        lbl.image = img                   # keep a reference so it isn't GC'd
        lbl.pack()

    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    x, y = place(position, sw, sh, w, h, margin)
    root.geometry(f"{w}x{h}+{x}+{y}")

    # Click-through + non-activating on Windows.
    root.update_idletasks()
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_NOACTIVATE = 0x08000000
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    except Exception:
        pass  # non-Windows or API hiccup: still shows, just not click-through

    # Animate like the game's own reward popups: fade in fast, hold, then
    # drift upward while fading out. A static blink-on/blink-off reads as a
    # glitch next to Marathon's animated UI.
    FADE_IN = 120                     # ms
    FADE_OUT = 450                    # ms
    RISE = max(20, h // 4) if rise_on else 0   # upward drift during fade-out
    TICK = 16                         # ~60fps
    hold = max(0, duration - FADE_IN - FADE_OUT)

    def set_alpha(a):
        try:
            root.attributes("-alpha", max(0.0, min(1.0, a)))
        except tk.TclError:
            pass

    def fade_in(step=0):
        t = step * TICK
        set_alpha(alpha * min(1.0, t / FADE_IN))
        if t < FADE_IN:
            root.after(TICK, fade_in, step + 1)
        else:
            root.after(hold, fade_out, 0)

    def fade_out(step=0):
        t = step * TICK
        p = min(1.0, t / FADE_OUT)
        ease = 1 - (1 - p) * (1 - p)          # ease-out
        set_alpha(alpha * (1.0 - p))
        root.geometry(f"{w}x{h}+{x}+{int(y - RISE * ease)}")
        if t < FADE_OUT:
            root.after(TICK, fade_out, step + 1)
        else:
            root.destroy()

    set_alpha(0.0)
    fade_in()
    root.mainloop()


if __name__ == "__main__":
    main()
