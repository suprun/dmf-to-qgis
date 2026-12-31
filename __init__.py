"""DMF import for QGIS."""


def classFactory(iface):
    from .plugin import DmfPlugin
    return DmfPlugin(iface)
