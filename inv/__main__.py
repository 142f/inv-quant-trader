"""支持 ``python -m inv`` 调用统一命令行入口。"""
from inv.cli import main

if __name__ == "__main__":
    raise SystemExit(main())