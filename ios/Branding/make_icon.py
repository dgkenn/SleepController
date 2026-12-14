# Draws ios/Branding/AppIcon.png (the iPhone and Watch icon): python3 make_icon.py AppIcon.png
# Needs cairocffi. RGB with no alpha channel: App Store Connect rejects icons with transparency.
import math, sys, cairocffi as cairo
S = 1024
def draw(path):
    surf = cairo.ImageSurface(cairo.FORMAT_RGB24, S, S)   # no alpha: App Store rejects icons with one
    c = cairo.Context(surf)
    # night sky: deep indigo, a little lighter toward the top-left
    g = cairo.RadialGradient(S*0.32, S*0.22, 40, S*0.5, S*0.55, S*0.95)
    g.add_color_stop_rgb(0, 0.17, 0.18, 0.42)
    g.add_color_stop_rgb(0.55, 0.07, 0.08, 0.22)
    g.add_color_stop_rgb(1, 0.03, 0.035, 0.11)
    c.set_source(g); c.paint()
    # a few quiet stars
    for x, y, r in [(0.22,0.24,5),(0.30,0.15,3.5),(0.78,0.20,4),(0.70,0.31,2.8),(0.84,0.40,3),(0.17,0.40,2.6)]:
        c.arc(S*x, S*y, r, 0, 2*math.pi); c.set_source_rgba(1,1,1,0.75); c.fill()
    # crescent moon: a disc minus an offset disc, warm cream to amber
    cx, cy, R = S*0.50, S*0.43, S*0.23
    c.push_group()
    mg = cairo.LinearGradient(cx-R, cy-R, cx+R, cy+R)
    mg.add_color_stop_rgb(0, 1.00, 0.95, 0.80)
    mg.add_color_stop_rgb(1, 0.98, 0.72, 0.38)
    c.arc(cx, cy, R, 0, 2*math.pi); c.set_source(mg); c.fill()
    c.set_operator(cairo.OPERATOR_CLEAR)
    c.arc(cx + R*0.42, cy - R*0.30, R*0.86, 0, 2*math.pi); c.fill()
    c.set_operator(cairo.OPERATOR_OVER)
    moon = c.pop_group()
    # soft glow behind the moon
    glow = cairo.RadialGradient(cx-R*0.3, cy+R*0.1, R*0.2, cx-R*0.3, cy+R*0.1, R*1.6)
    glow.add_color_stop_rgba(0, 1.0, 0.8, 0.5, 0.22); glow.add_color_stop_rgba(1, 1.0, 0.8, 0.5, 0.0)
    c.set_source(glow); c.paint()
    c.set_source(moon); c.paint()
    # three flowing waves = the water-cooled bed, cool teal to warm coral (temperature)
    cols = [((0.27,0.84,0.86),(0.44,0.62,1.00)),
            ((0.42,0.66,1.00),(0.78,0.52,0.98)),
            ((0.88,0.52,0.92),(1.00,0.55,0.45))]
    for i, (a, b) in enumerate(cols):
        y0 = S*(0.68 + i*0.075)
        amp = S*0.022
        x0, x1 = S*0.20, S*0.80
        c.new_path()
        n = 120
        for k in range(n+1):
            x = x0 + (x1-x0)*k/n
            y = y0 + amp*math.sin((k/n)*2*math.pi*1.5 + i*0.9)
            (c.move_to if k == 0 else c.line_to)(x, y)
        lg = cairo.LinearGradient(x0, 0, x1, 0)
        lg.add_color_stop_rgb(0, *a); lg.add_color_stop_rgb(1, *b)
        c.set_source(lg); c.set_line_width(S*0.034); c.set_line_cap(cairo.LINE_CAP_ROUND)
        c.stroke()
    surf.write_to_png(path)
draw(sys.argv[1])
