import sys


def main() -> int:
    # The status line runs on every Claude Code refresh: keep its import path stdlib only.
    if sys.argv[1:2] == ["statusline"]:
        from .statusline import main as statusline

        return statusline()
    from .cli import main as cli

    return cli(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
