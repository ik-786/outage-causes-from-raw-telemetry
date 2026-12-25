"""Draws the pictures of the README.

    python dev/make_figures.py [outage] [agent] [clocks] [experiment] [margins]        # needs matplotlib and pillow

outage: docs/outage.gif, how the second example spreads through the system
agent: docs/agent.png, what every version of a frontier agent's program gets right, from docs/agent.csv
clocks: docs/clocks.png, how the clocks of the traces show where the instances are
experiment: docs/experiment.png, the same hour with other sets of changes
margins: docs/margins.png, how much traffic each system of the task stands with the causes, and with other changes
"""

from __future__ import annotations

import io
import sys
import tempfile
import warnings
from itertools import combinations
from pathlib import Path

import matplotlib
import numpy as np

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.colors import LinearSegmentedColormap, LogNorm  # noqa: E402
from matplotlib.patches import FancyBboxPatch  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "simulation"), str(ROOT / "solution"), str(ROOT / "tests")]
import find_causes as F  # noqa: E402
from cases import answer, unpack  # noqa: E402
from changes import WARMUP, bad_share  # noqa: E402
from outages import EXAMPLES, HIDDEN  # noqa: E402

plt.rcParams.update(
    {
        "font.size": 9,
        "axes.labelsize": 9,
        "axes.titlesize": 9.5,
        "xtick.labelsize": 8.5,
        "ytick.labelsize": 8.5,
        "axes.titlelocation": "left",
        "axes.spines.top": False,
        "axes.spines.right": False,
        "savefig.dpi": 200,
    }
)
INK, SOFT, LINE, BLUE, RED = "#22262b", "#646c78", "#c3c9d2", "#1d5fd1", "#b3261e"
SLOW = LinearSegmentedColormap.from_list("slow", ["#eef1f5", "#f6cfc4", "#e88a72", "#c8402f", "#7f1310"])
PLACES = {
    "gateway": (0.95, 3.0),
    "site": (3.2, 4.9),
    "seating": (3.2, 3.55),
    "sales": (3.2, 2.2),
    "entry": (3.2, 0.85),
    "events": (5.75, 5.35),
    "artists": (5.75, 4.35),
    "price-list": (5.75, 3.35),
    "fraud-check": (5.75, 2.35),
    "mailer": (5.75, 1.35),
    "event-cache": (8.55, 5.35),
    "events-db": (8.55, 4.35),
    "seats-db": (8.55, 3.35),
    "card-acquirer": (8.55, 2.35),
    "mail-relay": (8.55, 1.35),
}
HOST = (0.95, 4.35)
NOTES = {
    ("more_calls", "site"): ("site", "asks price-list twice"),
    ("slower_code", "price-list"): ("price-list", "twice the CPU time"),
    ("slower_code", "artists"): ("artists", "twice the CPU time"),
    ("errors", "artists-2"): ("artists", "one instance fails"),
    ("slower_code", "seats-db"): ("seats-db", "a slower insert"),
    ("slower_disk", "seats-db"): ("seats-db", "a slower disk"),
    ("slower_partner", "card-acquirer"): ("card-acquirer", "slower answers"),
    ("leak", "seating"): ("seating", "a leak"),
    ("more_traffic", "POST /hold"): ("gateway", "more POST /hold"),
    ("errors", "mailer"): ("mailer", "some errors"),
    ("busy_host", "node-4"): ("node-4", "a busy neighbour"),
}


def times(r) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Mean time of a request at every component, as it measures it itself, over what the same requests took in the calm."""
    s, c, grid = r.system, r.compiled, None
    out = {}
    for name in PLACES:
        columns = c.columns(name)
        ops = [op for sv, op in c.ops if sv == name]
        n = secs = 0
        for i in s.instances(name):
            t, x = r.samples[i]
            grid = np.arange(np.ceil(t[0]) + 5, t[-1], 5.0) if grid is None else grid
            at = lambda k: np.diff(np.interp(grid, t, x[:, columns.index(k)]))  # noqa: E731
            n = n + np.array([at(f"ok {op}") + at(f"bad {op}") for op in ops])
            secs = secs + np.array([at(f"secs {op}") for op in ops])
        calm = grid[1:] < WARMUP + 145
        mean = secs[:, calm].sum(axis=1) / np.maximum(n[:, calm].sum(axis=1), 1)
        want = mean @ n
        wide = np.ones(3)  # 15 s
        out[name] = np.convolve(secs.sum(axis=0), wide, "same") / np.maximum(np.convolve(want, wide, "same"), 1e-9)
    return grid[1:] - WARMUP, out


def outage():
    from PIL import Image

    o = EXAMPLES["example_2"]
    r = o.run(end=2580.0, scrape=5.0)
    clock, slow = times(r)
    grid, bad = bad_share(r)
    moments = [*np.arange(60, 2150, 30), *np.arange(2150, 2520, 7)]
    links = sorted(
        {(a, b) for a, b in r.compiled.links if a in PLACES and b in PLACES}
        | {("gateway", x) for x in ("site", "seating", "sales", "entry")}
    )
    frames = []
    for k, t in enumerate([*moments, *[2520] * 14]):
        last = k >= len(moments)
        fig = plt.figure(figsize=(9.2, 5.5), dpi=100, facecolor="white")
        ax = fig.add_axes((0, 0.29, 1, 0.68), xlim=(0, 10), ylim=(0.35, 6.25))
        ax.axis("off")
        for a, b in links:
            (x0, y0), (x1, y1) = PLACES[a], PLACES[b]
            u = np.linspace(0, 1, 30)
            across = x0 - 0.72 - 0.3 * np.sin(np.pi * u) if x0 == x1 else x0 + 0.72 + (x1 - x0 - 1.44) * u
            ax.plot(across, y0 + (y1 - y0) * (3 * u**2 - 2 * u**3), color=LINE, lw=1, zorder=1)
        now = int(np.searchsorted(clock, t)) - 1
        for name, (x, y) in PLACES.items():
            value = float(np.clip(slow[name][now], 1, 30))
            colour = SLOW(LogNorm(1.15, 30)(max(value, 1.15)))
            guilty = last and any(c.where == name for c in o.causes)
            ax.add_patch(
                FancyBboxPatch(
                    (x - 0.72, y - 0.25),
                    1.44,
                    0.5,
                    boxstyle="round,pad=0,rounding_size=0.1",
                    fc=colour,
                    ec=BLUE if guilty else SOFT,
                    lw=2.6 if guilty else 0.8,
                    zorder=2,
                )
            )
            dark = np.dot(colour[:3], (0.299, 0.587, 0.114)) < 0.5
            ax.text(
                x,
                y,
                name + (f"   × {value:.0f}" if value >= 1.75 else ""),
                ha="center",
                va="center",
                color="white" if dark else INK,
                fontsize=9,
                zorder=3,
            )
        ax.add_patch(
            FancyBboxPatch(
                (HOST[0] - 0.72, HOST[1] - 0.25),
                1.44,
                0.5,
                boxstyle="round,pad=0,rounding_size=0.1",
                fc="white",
                ec=SOFT,
                lw=0.8,
                ls="--",
                zorder=2,
            )
        )
        ax.text(*HOST, "node-4 (host)", ha="center", va="center", color=SOFT, fontsize=9, zorder=3)
        lines = {}
        for c in sorted(o.changes, key=lambda c: c.at):
            if t >= c.at:
                name, note = NOTES[c.what, c.where]
                x, y = PLACES.get(name, HOST)
                quiet = last and c not in o.causes
                ax.text(
                    x - 0.7,
                    y + 0.29 + 0.19 * lines.get(name, 0),
                    "▲ " + note,
                    color="#a9b1bc" if quiet else BLUE,
                    fontsize=8,
                    ha="left",
                    va="bottom",
                    zorder=3,
                )
                lines[name] = lines.get(name, 0) + 1
        minutes = f"minute {int(t // 60)}:{int(t % 60):02d}"
        ax.text(0.25, 5.95, minutes, fontsize=13, color=INK, weight="bold", va="center")
        ax.text(0.25, 5.55, "× : mean time of a request\nover its usual time", fontsize=8, color=SOFT, va="top")
        if last:
            ax.text(0.25, 1.55, "Neither of the two\nwould have done it\nalone.", fontsize=10.5, color=BLUE, va="top")
        ax = fig.add_axes((0.075, 0.085, 0.9, 0.19), xlim=(0, 42.5), ylim=(0, 1))
        seen = grid <= t
        ax.plot(grid[seen] / 60, bad["GET /event"][seen], color=RED, lw=2)
        ax.axhline(0.1, color=SOFT, lw=0.8, ls=(0, (4, 3)))
        ax.text(0.25, 0.13, "alarm at 10 %", color=SOFT, fontsize=8, va="bottom")
        for c in o.changes:
            if t >= c.at:
                ax.plot(
                    c.at / 60,
                    0.0,
                    marker="^",
                    ms=7,
                    color=LINE if last and c not in o.causes else BLUE,
                    clip_on=False,
                    zorder=6 if c in o.causes else 5,
                )
        ax.set_yticks([0, 0.5, 1], ["0", "50 %", "100 %"])
        ax.set_xticks(range(0, 41, 5), [f"{m} min" for m in range(0, 41, 5)])
        ax.set_title(
            "bad requests of GET /event in the last two minutes, and the eleven changes (▲)", fontsize=9, color=INK, pad=4
        )
        file = io.BytesIO()
        fig.savefig(file, dpi=100, format="png")
        plt.close(fig)
        frames.append(Image.open(file).convert("RGB"))
    palette = frames[-15].quantize(96, method=Image.Quantize.MEDIANCUT)
    colours = np.array(palette.getpalette()).reshape(-1, 3)
    colours[colours.min(axis=1) > 248] = 255  # white stays white
    palette.putpalette(colours.ravel().tolist())
    frames = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames]
    pace = [70] * (len(moments) - 53) + [110] * 53 + [350] * 14
    frames[0].save(
        ROOT / "docs" / "outage.gif", save_all=True, append_images=frames[1:], duration=pace, loop=0, optimize=False, disposal=1
    )


def agent():
    rows = [line.split(",") for line in (ROOT / "docs" / "agent.csv").read_text().splitlines()[1:]]
    hours, right = np.array([[int(r[0]) / 60, int(r[1])] for r in rows]).T
    fig, ax = plt.subplots(figsize=(7.4, 2.6), layout="constrained")
    ax.axhline(36, color=SOFT, lw=0.8, ls=(0, (4, 3)))
    ax.text(0.03, 35.8, "needed: 36 of 36", color=SOFT, va="top")
    ax.step([*hours, 4], [*right, right[-1]], where="post", color=BLUE, lw=1.4)
    ax.plot(hours, right, "o", ms=4, color=BLUE)
    ax.annotate(
        f"{right.max():.0f}", (hours[right.argmax()], right.max()), (-4, 5), textcoords="offset points", color=BLUE, ha="right"
    )
    ax.annotate(f"{right[-1]:.0f} handed in", (4, right[-1]), (0, -13), textcoords="offset points", color=BLUE, ha="right")
    ax.set(xlim=(0, 4), ylim=(20, 37), ylabel="outages right")
    ax.set_xticks(range(5), ["0", "1 h", "2 h", "3 h", "4 h"])
    ax.set_yticks([20, 24, 28, 32, 36])
    fig.savefig(ROOT / "docs" / "agent.png")


def clocks():
    case = F.Case(ROOT / "environment" / "app" / "examples" / "example_1")
    listed = {i: h for v in case.inventory["services"].values() for i, h in v["instances"].items() if i in case.clock}
    hosts = sorted(set(listed.values()) | {case.host_of[i] for i in listed})
    fig, ax = plt.subplots(figsize=(7.4, 3.1), layout="constrained")
    for row in range(len(hosts)):
        ax.axhline(row, color="#eceff3", lw=1, zorder=0)
    here = {}
    for i, h in listed.items():
        x, row, home = 1000 * case.clock[i], hosts.index(h), hosts.index(case.host_of[i])
        if row == home:
            here.setdefault((row, round(x)), []).append(x)
            continue
        up = -1 if home < row else 1
        ax.plot(x, row, "o", ms=6, mfc="white", mec=RED, mew=1.4, zorder=3)
        ax.annotate(
            "", (x, home - 0.22 * up), (x, row + 0.18 * up), arrowprops={"arrowstyle": "->", "color": RED, "lw": 1.2}, zorder=4
        )
        ax.text(x + 8, row, i, color=RED, va="center")
    for (row, _), x in here.items():
        ax.plot(x, [row] * len(x), "o", ms=7, color=BLUE, zorder=2)
        ax.text(
            np.mean(x) - 9,
            row,
            f"{len(x)} instances",
            color=SOFT,
            fontsize=8,
            ha="right",
            va="center",
            bbox={"color": "white", "pad": 0.5},
            zorder=1,
        )
    ax.set(
        ylim=(len(hosts) - 0.5, -0.5),
        xlim=(1000 * min(case.clock.values()) - 100, 1000 * max(case.clock.values()) + 80),
        xlabel="clock of the instance in the traces, ms before or after the average",
    )
    ax.set_yticks(range(len(hosts)), hosts)
    ax.set_ylabel("host in the inventory")
    fig.savefig(ROOT / "docs" / "clocks.png")


def experiment():
    o = EXAMPLES["example_2"]
    more, slower = o.causes
    runs = [
        ("all eleven changes", o.changes),
        ("nothing but the two causes", o.causes),
        ("without the release of site", [c for c in o.changes if c is not more]),
        ("without that of price-list", [c for c in o.changes if c is not slower]),
    ]
    fig, axes = plt.subplots(1, 4, figsize=(9.6, 2.35), sharey=True, layout="constrained")
    for (title, changes), ax in zip(runs, axes):
        grid, bad = bad_share(o.run(changes, 2595.0))
        for name, share in bad.items():
            if name != "GET /event":
                ax.plot(grid / 60, share, color=LINE, lw=1)
        ax.plot(grid / 60, bad["GET /event"], color=RED, lw=2)
        ax.axhline(0.1, color=SOFT, lw=0.8, ls=(0, (4, 3)))
        for c in o.changes:
            ax.plot(
                c.at / 60,
                -0.03,
                marker="^",
                ms=5.5,
                color=BLUE if c in changes else "white",
                mec=BLUE,
                mew=0.8,
                clip_on=False,
                zorder=6 if c in o.causes else 5,
            )
        ax.set(xlim=(0, 43.3), ylim=(-0.03, 1))
        ax.set_xticks([0, 20, 40], ["0", "20", "40 min"])
        ax.set_title(title, color=INK)
    axes[0].set_yticks([0, 0.1, 0.5, 1], ["0", "10 %", "50 %", "100 %"])
    axes[0].set_ylabel("bad requests")
    axes[0].annotate("GET /event", (37.6, 0.8), (14.5, 0.8), color=RED, va="center")
    fig.savefig(ROOT / "docs" / "experiment.png")


def margins():
    warnings.filterwarnings("ignore")
    fig, ax = plt.subplots(figsize=(7.4, 6.4), layout="constrained")
    for row, name in enumerate(HIDDEN):
        file = ROOT / "tests" / "outages" / f"{name}.zip"
        with tempfile.TemporaryDirectory() as tmp:
            unpack(file, Path(tmp))
            case = F.Case(Path(tmp))
        m, truth = F.measure(case), answer(file)["causes"]
        found = [x for x in m.changes if x.since <= case.alarm["time"] < x.until + 240]
        sets = [()] + [(x,) for x in found] + [p for p in combinations(found, 2) if p[0].until > p[1].since + F.CELL]
        limit = F.limits(m, sets)
        true = lambda x: any(
            (x.what, x.where) == (t["what"], t["where"]) and abs(F.moment(case, x) - t["since"]) <= 60 for t in truth
        )  # noqa: E731
        size = len(truth)
        ours = min(q for q, x in zip(limit, sets) if len(x) == size and all(true(y) for y in x))
        rest = [q for q, x in zip(limit, sets) if len(x) <= max(size, 1) and sum(true(y) for y in x) < size] if size else []
        ax.plot([min(q, 1.4) for q in rest], [row] * len(rest), "o", ms=4, color=LINE, zorder=2)
        ax.plot(max(ours, 0.75), row, "o", ms=8, color=BLUE, zorder=3)
    ax.axvline(1, color=SOFT, lw=0.8, ls=(0, (4, 3)))
    ax.set(ylim=(len(HIDDEN) - 0.4, -0.6), xlabel="traffic that the system stands, over the traffic at the alarm")
    ax.set_yticks(range(len(HIDDEN)), [f"{n.split('_')[1]}" for n in HIDDEN])
    ax.set_xticks([0.75, 0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.4], ["≤ 0.75", "0.8", "0.9", "1", "1.1", "1.2", "1.3", "≥ 1.4"])
    fig.savefig(ROOT / "docs" / "margins.png")


if __name__ == "__main__":
    (ROOT / "docs").mkdir(exist_ok=True)
    for name in sys.argv[1:] or ["outage", "agent", "clocks", "experiment", "margins"]:
        {"outage": outage, "agent": agent, "clocks": clocks, "experiment": experiment, "margins": margins}[name]()
