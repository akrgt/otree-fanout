from otree.api import *

doc = "Introduction and consent. Groups are formed at the start of the next app (pgg)."


class C(BaseConstants):
    NAME_IN_URL = 'intro'
    PLAYERS_PER_GROUP = None
    NUM_ROUNDS = 1


class Subsession(BaseSubsession):
    pass


class Group(BaseGroup):
    pass


class Player(BasePlayer):
    consent = models.BooleanField(label='Do you agree to take part?', choices=[[True, 'I agree']])


class Intro(Page):
    form_model = 'player'
    form_fields = ['consent']


page_sequence = [Intro]
