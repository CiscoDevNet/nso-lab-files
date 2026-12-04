"""Period conversion and explicit resource ownership, without NSO IO."""
from decimal import Decimal, InvalidOperation
import re

DEVICES = ('xr-1','xr-2','xr-3','xr-4')
PLUGIN = 'lab-temperature-kafka'
OWNER = 'lab-temperature'
OWNER_SETTING = 'lab-temperature-owner'
NAMES = re.compile(r'^lab-temperature-[0-9a-f]{32}-xr-[1-4]$')
XPATH = "/oc-platform:components/component[name='Chassis']/state/temperature/instant"


def period(value):
    try:
        seconds = Decimal(str(value))
        ticks = seconds * 100
        if not seconds.is_finite() or not Decimal('0.10') <= seconds <= 3600 or ticks != ticks.to_integral_value():
            raise ValueError
        return int(ticks)
    except (ValueError, InvalidOperation):
        raise ValueError('Interval must be 0.10..3600 seconds in whole centiseconds')


def resource(generation, device):
    return 'lab-temperature-' + generation.replace('-', '') + '-' + device


def owned(name, settings):
    return bool(NAMES.fullmatch(name)) and settings.get(OWNER_SETTING) == OWNER and settings.get('plugin') == PLUGIN
