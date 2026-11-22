from os import environ

# Test project for otree-fanout: introduction (intro) -> public goods game in groups of four (pgg).
# Conditions differ in the session config value mpcr. Each oTree server runs one condition.

def _cfg(name, mpcr):
    return dict(name=name, display_name=f'Public goods game (MPCR {mpcr})',
                app_sequence=['intro', 'pgg'], num_demo_participants=4, mpcr=mpcr)

SESSION_CONFIGS = [_cfg('pgg_low', 0.3), _cfg('pgg_high', 0.5)]
SESSION_CONFIG_DEFAULTS = dict(real_world_currency_per_point=1.00, participation_fee=0.00, doc="")
ROOMS = [dict(name='main', display_name='main')]
PARTICIPANT_FIELDS = []
SESSION_FIELDS = []
LANGUAGE_CODE = 'en'
REAL_WORLD_CURRENCY_CODE = 'USD'
USE_POINTS = True
ADMIN_USERNAME = 'admin'
ADMIN_PASSWORD = environ.get('OTREE_ADMIN_PASSWORD')
DEMO_PAGE_INTRO_HTML = ""
SECRET_KEY = environ.get('OTREE_SECRET_KEY', 'dev-only-not-secret')
