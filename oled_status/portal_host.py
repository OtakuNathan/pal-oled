"""Host this display independently of the resident and its physical driver."""
from pal.plugins.observer_sidecar import run


def prototype():
    from status_provider import OledStatusProvider
    return OledStatusProvider()


if __name__ == "__main__":
    run(__file__, inspections=("oled_status_status",), prototype=prototype)
