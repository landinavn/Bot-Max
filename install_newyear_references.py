"""Install the approved New Year references from the owner's ZIP without re-encoding."""

import argparse
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from newyear_cards import REFERENCE_DIRECTORY, REFERENCE_LIMIT


ORIGINALS = {
    "stage_stars": (
        "07eb5594-cc93-453d-9464-10a010434c27.png",
        "1bad4cb9a1cb27380bcfeaf387ef9fb930124eb5e6e139a1842d4bd87d0e079d",
    ),
    "luxury_tree": (
        "b03451f7-fa91-494b-a457-911813aec158.png",
        "4db9b9a4193c4ece2a58575204030b5b2eeeb851a287fd296f1d5dc1236638ce",
    ),
    "grand_staircase": (
        "39713dda-1de9-4ffb-a474-1b14291128ac.png",
        "c6fae7470c49d6e090f95d3cb9780941b191e8ab92b1afbb6e47b82dd22c0d5d",
    ),
}


def install(archive: Path, destination: Path) -> int:
    images = {}
    with ZipFile(archive) as source:
        for template, (member, digest) in ORIGINALS.items():
            info = source.getinfo(member)
            if not 0 < info.file_size <= REFERENCE_LIMIT:
                raise ValueError(f"Недопустимый размер файла для {template}.")
            data = source.read(info)
            if sha256(data).hexdigest() != digest:
                raise ValueError(f"SHA-256 файла для {template} не совпадает с оригиналом.")
            images[destination / f"{template}.png"] = data

    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    missing = []
    for path, data in images.items():
        if path.is_symlink():
            raise ValueError(f"В каталоге уже есть символьная ссылка {path.name}.")
        if path.exists():
            if not path.is_file() or path.stat().st_size != len(data) or path.read_bytes() != data:
                raise ValueError(f"В каталоге уже есть другой файл {path.name}.")
        else:
            missing.append(path)

    if missing:
        with TemporaryDirectory(dir=destination) as staging:
            for path in missing:
                staged = Path(staging) / path.name
                staged.write_bytes(images[path])
                staged.chmod(0o600)
            for path in missing:
                os.link(Path(staging) / path.name, path)
    return len(images)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--directory", type=Path, default=REFERENCE_DIRECTORY)
    args = parser.parse_args()
    count = install(args.archive, args.directory)
    print(f"Оригиналы проверены и готовы к использованию: {count}.")


if __name__ == "__main__":
    main()
