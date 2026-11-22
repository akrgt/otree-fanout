import random

from otree.api import *

doc = "Public goods game in groups of four. Groups form by arrival time; answers that time out are filled at random and flagged."


class C(BaseConstants):
    NAME_IN_URL = 'pgg'
    PLAYERS_PER_GROUP = 4
    NUM_ROUNDS = 3
    ENDOWMENT = 20
    T_CONTRIBUTE = 30
    T_RESULTS = 20


class Subsession(BaseSubsession):
    pass


class Group(BaseGroup):
    total = models.IntegerField()
    n_auto = models.IntegerField(initial=0, doc='number of answers filled at random in this round')


class Player(BasePlayer):
    contribution = models.IntegerField(min=0, max=C.ENDOWMENT, label='Your contribution (0-20)')
    auto_filled = models.BooleanField(initial=False, doc='filled at random after a timeout')


def set_payoffs(group: Group):
    players = group.get_players()
    group.total = sum(p.contribution for p in players)
    group.n_auto = sum(1 for p in players if p.auto_filled)
    mpcr = group.session.config['mpcr']
    for p in players:
        p.payoff = C.ENDOWMENT - p.contribution + round(group.total * mpcr)


class GroupWait(WaitPage):
    group_by_arrival_time = True

    @staticmethod
    def is_displayed(player: Player):
        return player.round_number == 1


class Contribute(Page):
    form_model = 'player'
    form_fields = ['contribution']
    timeout_seconds = C.T_CONTRIBUTE

    @staticmethod
    def before_next_page(player: Player, timeout_happened):
        if timeout_happened:
            player.contribution = random.randint(0, C.ENDOWMENT)
            player.auto_filled = True


class ResultsWait(WaitPage):
    after_all_players_arrive = set_payoffs


class Results(Page):
    timeout_seconds = C.T_RESULTS


class Finish(Page):
    @staticmethod
    def is_displayed(player: Player):
        return player.round_number == C.NUM_ROUNDS

    @staticmethod
    def vars_for_template(player: Player):
        clean = all(g.n_auto == 0 for g in player.group.in_all_rounds())
        return dict(clean=clean, total=sum(p.payoff for p in player.in_all_rounds()))


page_sequence = [GroupWait, Contribute, ResultsWait, Results, Finish]
