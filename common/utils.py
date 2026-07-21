"""
common/utils.py — Shared utility functions for desc-work notebooks.

Add reusable functions here to avoid duplicating code across topics.
"""

from pathlib import Path

import matplotlib.pyplot as plt


def setup_plotting(figsize=(10, 6), dpi=100, style="default"):
    """Configure matplotlib defaults for consistent plots across notebooks."""
    plt.style.use(style)
    plt.rcParams.update({
        "figure.figsize": figsize,
        "figure.dpi": dpi,
        "axes.grid": True,
        "grid.alpha": 0.3,
        "font.size": 12,
        "axes.labelsize": 13,
        "axes.titlesize": 14,
        "legend.fontsize": 11,
        "xtick.labelsize": 11,
        "ytick.labelsize": 11,
        "figure.constrained_layout.use": True,
    })


def detect_rsp_location():
    """Detect which Rubin Science Platform we are running on.

    Returns
    -------
    str
        'usdf' if on the USDF RSP, 'idf' if on the IDF (data.lsst.cloud),
        'local' otherwise.
    """
    home = str(Path.home())
    if "/sdf/" in home or home.startswith("/home/r/"):
        return "usdf"
    elif "/home/" in home:
        return "idf"
    return "local"
