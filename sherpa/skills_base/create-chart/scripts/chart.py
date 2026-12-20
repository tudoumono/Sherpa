"""数値系列から日本語の PNG を作成する。"""

import math
import os
from io import BytesIO
from pathlib import Path


def _numbers(values):
    return all(type(v) in (int, float) and math.isfinite(v) for v in values)


def _draw(ax, kind, x, series):
    if kind == "box":
        ax.boxplot(list(series.values()))
        ax.set_xticks(range(1, len(series) + 1), list(series))
    elif kind == "hist":
        ax.hist(list(series.values()), label=list(series))
    else:
        width = 0.8 / len(series)
        for j, (label, values) in enumerate(series.items()):
            if kind == "bar":
                positions = [i + width * (j - (len(series) - 1) / 2) for i in range(len(x))]
                ax.bar(positions, values, width=width, label=label)
                ax.set_xticks(range(len(x)), x)
            elif kind == "line":
                ax.plot(x, values, marker="o", label=label)
            else:
                ax.scatter(x, values, label=label)
    if kind != "box":
        ax.legend()


def render(kind, x, series, *, title, xlabel, ylabel, note, path):
    target = Path(path)
    if target.parent != Path(".") or target.suffix != ".png":
        raise ValueError("直下の新しい PNG 名を指定してください")
    if kind not in ("bar", "line", "scatter", "hist", "box") or not series:
        raise ValueError("図の種類と系列を確認してください")
    if not all(isinstance(s, str) and s.strip() for s in (title, xlabel, ylabel, note, *series)):
        raise ValueError("見出し、軸、集計条件、系列名を記入してください")
    if any(not values or not _numbers(values) for values in series.values()):
        raise ValueError("空系列、欠損値、非数値を確認してください")
    if kind in ("hist", "box"):
        if x:
            raise ValueError("分布では x を空にしてください")
    elif any(len(x) != len(values) for values in series.values()):
        raise ValueError("横軸と系列の件数が一致しません")
    elif not _numbers(x) and (kind == "scatter" or not all(isinstance(v, str) for v in x)):
        raise ValueError("横軸の型を確認してください")
    elif kind != "scatter" and len(set(x)) != len(x):
        raise ValueError("横軸が重複しています")

    os.environ["MPLBACKEND"] = "Agg"
    import matplotlib as mpl
    from matplotlib import font_manager
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    names = {f.name for f in font_manager.fontManager.ttflist}
    font = next((s for s in ("Noto Sans CJK JP", "IPAexGothic", "Hiragino Sans", "IPAGothic") if s in names), None)
    if not font:
        raise RuntimeError("日本語フォントを確認してください")
    with mpl.rc_context({"font.family": font, "text.usetex": False, "text.parse_math": False,
                         "axes.unicode_minus": False}):
        fig = Figure(figsize=(9, 5), dpi=160, layout="constrained")
        canvas = FigureCanvasAgg(fig)
        ax = fig.subplots()
        _draw(ax, kind, x, series)
        ax.set(title=title, xlabel=f"{xlabel}\n{note}", ylabel=ylabel, axisbelow=True)
        ax.grid(axis="y", alpha=0.25)
        data = BytesIO()
        canvas.print_png(data)
    with target.open("xb") as output:
        output.write(data.getbuffer())
