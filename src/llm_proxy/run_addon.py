"""Entry point for mitmproxy -s run_addon.py."""

import os
from importlib import import_module, reload

import llm_proxy.addon as proxy_addon
import llm_proxy.community_android as community_android
import llm_proxy.manager.file_based as file_based

from llm_proxy.community_android_diagnostics import CommunityAndroidDiagnostics
from llm_proxy.community_ios import CommunityIOSProbe, PHONE as IOS_PHONE
from llm_proxy.models import ProxyConfig
from llm_proxy.self_connect import SelfConnectGuard

_rules_path = os.environ.get("LLM_PROXY_RULES", "rules.yaml")
_config = ProxyConfig(
    scenario_id_header=os.environ.get("BEACON_PROXY_SCENARIO_ID_HEADER", "X-Scenario-ID"),
)
# mitmproxy reloads this entry point while keeping imported modules cached.
if not hasattr(file_based.FileBasedManager, "get_community_android_variant"):
    reload(file_based)
if "private_client_ips" not in proxy_addon.LLMProxyAddon.__init__.__annotations__:
    reload(proxy_addon)

# Both platform mocks use the same payload and detail-routing helpers.
reload(community_android)
community_ios_mock = reload(import_module("llm_proxy.community_ios_mock"))

_manager = file_based.FileBasedManager(_rules_path, _config)
_community = community_android.integrated_mock(_rules_path, _manager)
_ios_probe = CommunityIOSProbe(_rules_path)
addons = [SelfConnectGuard(), _ios_probe, proxy_addon.LLMProxyAddon(
    _manager, (_community.sources if _community else frozenset()) | {IOS_PHONE},
)]
if _community:
    addons.append(_community)
    addons.append(CommunityAndroidDiagnostics(_rules_path, _manager, _community.sources))

addons.append(community_ios_mock.CommunityIOSMock(_rules_path, _manager))
