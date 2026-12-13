def classFactory(iface):
    from .plugin import ParallelRunPlugin

    return ParallelRunPlugin(iface)
