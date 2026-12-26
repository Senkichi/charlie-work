from __future__ import annotations

import sys
from typing import IO


def main(argv: list[str]) -> None:
    destinations: list[IO[bytes]] = []
    for path in argv[:2]:
        try:
            destinations.append(open(path, mode="ab"))  # noqa: SIM115
        except OSError:
            continue
    try:
        for line in sys.stdin.buffer:
            live: list[IO[bytes]] = []
            for destination in destinations:
                try:
                    destination.write(line)
                    destination.flush()
                except OSError:
                    continue
                live.append(destination)
            destinations = live
    finally:
        for destination in destinations:
            try:
                destination.close()
            except OSError:
                pass


if __name__ == "__main__":
    main(sys.argv[1:])
