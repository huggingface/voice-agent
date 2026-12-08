def pytest_addoption(parser):
    parser.addoption("--dist", default=None,
                     help="directory with an already built wheel to check (default: build one with `uv build`)")
