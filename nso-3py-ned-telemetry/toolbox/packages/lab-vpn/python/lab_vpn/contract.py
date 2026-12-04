"""Fixed fixture paths and reserved ownership names; no NSO dependency."""
import re

DEVICES = ('xr-1', 'xr-2', 'xr-3', 'xr-4')
PEERS = {'left': '10.0.0.2', 'right': '10.0.0.1'}
OWNED = re.compile(r'^lab-vpn-[0-9a-f]{32}-[0-9a-f]{8}-(left|right)$')


def resource_name(generation, epoch, role):
    return f'lab-vpn-{generation.replace("-", "")}-{epoch}-{role}'


def xpath(role):
    return ("/oc-netinst:network-instances/network-instance[name='VPN-LAB']/protocols/"
            "protocol[identifier='oc-pol-types:BGP'][name='bgp']/bgp/neighbors/"
            f"neighbor[neighbor-address='{PEERS[role]}']/state/session-state")


def model_path(device, role):
    return (f'/ncs:devices/device{{{device}}}/live-status/oc-netinst:network-instances/'
            'network-instance{VPN-LAB}/protocols/protocol{oc-pol-types:BGP bgp}/bgp/'
            f'neighbors/neighbor{{{PEERS[role]}}}/state/session-state')
