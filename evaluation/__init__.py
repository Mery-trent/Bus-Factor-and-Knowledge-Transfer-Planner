"""RepoAtlas evaluation package with verified legacy source relocation."""
from evaluation.bus_factor.source_compat import install as _install_legacy_sources
_install_legacy_sources()
del _install_legacy_sources
