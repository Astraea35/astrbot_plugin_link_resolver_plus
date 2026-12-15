"""Load the checkout under its Plus name, even outside the AstrBot plugins directory."""
import sys
from pathlib import Path
from types import ModuleType

# Prefer the real framework to the optional stubs in the standalone media tests.
import astrbot.api.event  # noqa: F401
import astrbot.api.message_components  # noqa: F401

package = ModuleType("astrbot_plugin_link_resolver_plus")
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules[package.__name__] = package
