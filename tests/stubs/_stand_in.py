"""A class that can be named and imported but never used: any call or attribute raises."""


class StandIn:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("camera library stand-in: no camera in this test environment")

    def __class_getitem__(cls, item):
        return cls


def make(name):
    return type(name, (StandIn,), {})
