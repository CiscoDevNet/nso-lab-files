"""FASTMAP owns configuration; a deferred worker owns telemetry resources."""
import time
import uuid

import ncs
from ncs.application import Application, Service
from ncs.dp import Action
from ncs.cdb import Subscriber

from .engine import Engine


class Provision(Service):
    @Service.pre_modification
    def cb_pre_modification(self, tctx, op, kp, root, proplist):
        if op != ncs.dp.NCS_SERVICE_DELETE:
            service = ncs.maagic.get_node(root, kp)
            service.generation = str(uuid.uuid4())

    @Service.create
    def cb_create(self, tctx, root, service, proplist):
        template = ncs.template.Template(service)
        for role in ('left', 'right'):
            variables = ncs.template.Variables()
            variables.add('DEVICE', getattr(service, role + '_device'))
            template.apply('vpn-' + role, variables)


class Activation(Action):
    def init(self, engine):
        self.engine = engine

    @Action.action
    def cb_action(self, uinfo, name, kp, input, output, trans):
        self.engine.notification(str(input.device), str(input.subscription),
                                 str(input.kicker_id), input.tid)


class Retry(Action):
    @Action.action
    def cb_action(self, uinfo, name, kp, input, output, trans):
        service_name = str(kp[0][0])
        @ncs.maapi.retry_on_conflict()
        def retry():
            with ncs.maapi.single_write_trans(uinfo.username, 'lab-vpn-retry') as th:
                service = ncs.maagic.get_root(th).lv__lab_vpn.vpn[service_name]
                service.retry_sequence = (int(service.retry_sequence) + 1) % (2 ** 32)
                th.apply()
        retry()
        with ncs.maapi.single_read_trans(uinfo.username, 'lab-vpn-retry') as th:
            output.generation = ncs.maagic.get_root(th).lv__lab_vpn.vpn[service_name].generation


class Changes:
    def __init__(self, engine):
        self.engine = engine

    def pre_iterate(self):
        return {'changed': False, 'generations': set()}

    def iterate(self, kp, op, old, new, state):
        state['changed'] = True
        if str(kp).endswith('/generation') and new is not None:
            state['generations'].add(str(new))
        return ncs.ITER_RECURSE

    def should_post_iterate(self, state):
        return state['changed']

    def post_iterate(self, state):
        # Subscriber already acknowledged CDB; this only wakes deferred work.
        self.engine.changed(time.time_ns() // 1_000_000, state['generations'])


class Main(Application):
    def setup(self):
        self.engine = Engine(self.log)
        self.register_service('lab-vpn-servicepoint', Provision)
        self.register_action('lab-vpn-activation', Activation, self.engine)
        self.register_action('lab-vpn-retry', Retry)
        self.subscriber = Subscriber(app=self)
        self.subscriber.register('/lv:lab-vpn/vpn', Changes(self.engine), priority=100)
        self.subscriber.start()
        self.engine.start()

    def teardown(self):
        self.subscriber.stop()
        self.engine.stop()
