"""requirements.txt pinleri ile bu makinede kurulu sürümleri karşılaştırır.

    python scripts/surum_sapmasi.py

Neden gerekli: testler **kurulu** sürümle koşuyor, üretim (Docker) bu
dosyadaki **pini** kuruyor. İkisi ayrışırsa testlerin yeşil olması üretimin
çalıştığını kanıtlamaz.

Bu gerçek bir arızaya yol açtı: `anthropic` pini 0.42.0, lokalde 0.120.2.
`vision/claude_provider.py` yeni SDK'nın `thinking` ve `output_config`
parametrelerini gönderiyor; 0.42.0 tanımıyor. Üretimde her fiş

    TypeError: AsyncMessages.create() got an unexpected keyword argument 'thinking'

ile düştü, kullanıcı yalnızca "teknik hata" gördü. Lokalde hiç görülmedi.

Sapma tek başına hata değildir — pin bilerek geride tutulmuş olabilir. Ama
görünmez olmamalı. Çıkış kodu: sapma varsa 1.
"""
from __future__ import annotations

import importlib.metadata as md
import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent


def _pins(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    if not path.exists():
        return pins
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==([0-9][^\s;]*)", line)
        if match:
            pins[match.group(1)] = match.group(2)
    return pins


def _tuple(text: str) -> tuple[int, ...]:
    out = []
    for chunk in text.split(".")[:3]:
        digits = re.match(r"^\d+", chunk)
        out.append(int(digits.group()) if digits else 0)
    return tuple(out)


def main() -> int:
    drift: list[tuple[str, str, str]] = []
    missing: list[str] = []

    for filename in ("requirements.txt", "requirements-dev.txt"):
        pins = _pins(ROOT / filename)
        if not pins:
            continue
        print(f"\n{filename}")
        print(f"  {'paket':30}{'pin':>12}{'kurulu':>14}   durum")
        print("  " + "-" * 70)
        for name, pinned in pins.items():
            try:
                installed = md.version(name)
            except md.PackageNotFoundError:
                print(f"  {name:30}{pinned:>12}{'yok':>14}   (kurulu değil)")
                missing.append(name)
                continue
            same = _tuple(installed) == _tuple(pinned)
            mark = "aynı" if same else "SAPMA"
            print(f"  {name:30}{pinned:>12}{installed:>14}   {mark}")
            if not same:
                drift.append((name, pinned, installed))

    print()
    if not drift:
        print("Sapma yok: testler üretimdeki sürümlerle koşuyor.\n")
        return 0

    print(f"{len(drift)} pakette sapma var. Bu, test sonuçlarının üretimi")
    print("temsil etmediği anlamına gelir:")
    for name, pinned, installed in sorted(drift):
        print(f"  - {name}: üretim {pinned} kuracak, testler {installed} ile koştu")
    print()
    print("Seçenekler:")
    print("  1) Pinleri kurulu sürümlere hizala (testlerin kanıtladığı sürümler)")
    print("  2) Lokali pinlere indir (üretimle aynı ortamda geliştir)")
    print("  3) Bilerek bırak — ama o paketin sürüme duyarlı bir özelliğini")
    print("     kullanmadığından emin ol (anthropic'te tam bu oldu)")
    print()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
