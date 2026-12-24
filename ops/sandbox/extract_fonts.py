"""Build-time only: save the Simplified Chinese faces of the Noto CJK collections as standalone OTF files.
matplotlib and Pillow then find them by family name without collection indexes."""
import sys
from pathlib import Path

from fontTools.ttLib import TTCollection

source, target = Path(sys.argv[1]), Path(sys.argv[2])
target.mkdir(parents=True, exist_ok=True)
for path in sorted(source.glob("*.ttc")):
    for font in TTCollection(str(path)).fonts:
        family, style = font["name"].getDebugName(1), font["name"].getDebugName(2)
        if " SC" in family:  # 每个集合里有 Sans/Mono（或 Serif）各一份简体字面
            out = target / f"{family.replace(' ', '')}-{style.replace(' ', '')}.otf"
            font.save(str(out))
            print(out.name, family, style)
