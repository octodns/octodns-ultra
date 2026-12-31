#
#
#

from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

from helpers import UNMANAGED, with_managed_by, without_managed_by

from octodns.provider import SupportsException
from octodns.record import Record
from octodns.zone import Zone

from octodns_ultra import UltraProvider

MANAGED = ({}, {'included': ['test']})
MSG = 'is not supported by UltraDNS'
NAMES = ('a.*', 'w*')


class TestUltraProviderUnmanaged(TestCase):
    def _provider(self, strict_supports):
        provider = UltraProvider(
            'test', 'acct', 'user', 'pass', strict_supports=strict_supports
        )
        provider._zones = {
            'unit.tests.': {'name': 'unit.tests.', 'valimailMonitor': False}
        }
        # live, differing copies of the records
        live = [
            {
                'ownerName': f'{name}.unit.tests.',
                'rrtype': 'A (1)',
                'ttl': 300,
                'rdata': ['9.9.9.9'],
            }
            for name in NAMES + ('gone',)
        ]
        provider._get = Mock(
            return_value={
                'rrSets': live,
                'resultInfo': {
                    'offset': 0,
                    'returnedCount': len(live),
                    'totalCount': len(live),
                },
            }
        )
        provider._post = Mock()
        provider._put = Mock()
        provider._delete = Mock()
        return provider

    def _desired(self, name, octodns):
        data = {'ttl': 300, 'type': 'A', 'value': '1.2.3.4', 'octodns': octodns}
        return self._zone(name, data)

    def _zone(self, name, data, sub_zones=[]):
        zone = Zone('unit.tests.', sub_zones)
        record = Record.new(zone, name, data, lenient=True)
        zone.add_record(record, lenient=True)
        # something for the target to do regardless
        zone.add_record(
            Record.new(
                zone, 'other', {'ttl': 3600, 'type': 'A', 'value': '2.3.4.5'}
            )
        )
        return zone, record

    def _plan(self, provider, zone):
        with patch.object(provider.log, 'warning') as warning:
            plan = provider.plan(zone)
        # the zone has no root NS, which isn't what's being tested
        return plan, [
            c.args for c in warning.call_args_list if 'root NS' not in c.args[0]
        ]

    def _changes(self, plan):
        return sorted(
            (c.__class__.__name__, c.record.name) for c in plan.changes
        )

    def _desired_record(self, plan, name):
        return next((r for r in plan.desired.records if r.name == name), None)

    @with_managed_by()
    def test_unmanaged(self):
        for name in NAMES:
            for octodns in UNMANAGED:
                with self.subTest(name=name, octodns=octodns):
                    provider = self._provider(strict_supports=True)
                    zone, record = self._desired(name, octodns)
                    before = deepcopy(record.data)

                    plan, warnings = self._plan(provider, zone)

                    self.assertEqual([], warnings)
                    deleted = sorted(set(NAMES + ('gone',)) - {name})
                    self.assertEqual(
                        sorted(
                            [('Create', 'other')]
                            + [('Delete', n) for n in deleted]
                        ),
                        self._changes(plan),
                    )
                    provider.apply(plan)
                    self.assertEqual(
                        [
                            f'/zones/unit.tests./rrsets/A/{n}.unit.tests.'
                            for n in deleted
                        ],
                        sorted(
                            c.args[0] for c in provider._delete.call_args_list
                        ),
                    )
                    provider._put.assert_not_called()
                    provider._post.assert_called_once()
                    self.assertEqual(before, record.data)

    @with_managed_by()
    def test_managed(self):
        for name in NAMES:
            for octodns in MANAGED:
                with self.subTest(name=name, octodns=octodns):
                    provider = self._provider(strict_supports=False)
                    zone, _ = self._desired(name, octodns)

                    plan, warnings = self._plan(provider, zone)

                    self.assertEqual(1, len(warnings))
                    self.assertIn(MSG, warnings[0][1])
                    self.assertEqual('omitting record', warnings[0][2])
                    self.assertIsNone(self._desired_record(plan, name))
                    self.assertIn(('Delete', name), self._changes(plan))

                    provider = self._provider(strict_supports=True)
                    with self.assertRaises(SupportsException) as ctx:
                        provider.plan(zone)
                    self.assertIn(MSG, str(ctx.exception))

    def test_old_core(self):
        with without_managed_by():
            for octodns in UNMANAGED:
                with self.subTest(octodns=octodns):
                    zone, _ = self._desired('a.*', octodns)

                    provider = self._provider(strict_supports=True)
                    with self.assertRaises(SupportsException) as ctx:
                        provider.plan(zone)
                    self.assertIn(MSG, str(ctx.exception))

                    provider = self._provider(strict_supports=False)
                    plan, warnings = self._plan(provider, zone)
                    self.assertIn(MSG, warnings[0][1])
                    self.assertIsNone(self._desired_record(plan, 'a.*'))
