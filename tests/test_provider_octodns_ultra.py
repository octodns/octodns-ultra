#
#
#

from json import load as json_load
from os.path import dirname, join
from unittest import TestCase
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs

from requests import HTTPError
from requests_mock import ANY
from requests_mock import mock as requests_mock

from octodns.provider import SupportsException
from octodns.provider.yaml import YamlProvider
from octodns.record import Record
from octodns.zone import Zone

from octodns_ultra import UltraNoZonesExistException, UltraProvider


def _get_provider():
    '''
    Helper to return a provider with an already-cached auth token
    '''
    provider = UltraProvider(
        'test', 'testacct', 'user', 'pass', strict_supports=False
    )

    with requests_mock() as mock:
        mock.post(
            f'{provider._api_base_url}/authorization/token',
            status_code=200,
            text='{"token type": "Bearer", "refresh_token": "abc", '
            '"access_token":"123", "expires_in": "3600"}',
        )
        provider._login('user', 'pass')

    return provider


class TestUltraProvider(TestCase):
    expected = Zone('unit.tests.', [])
    empty_body = [{"errorCode": 70002, "errorMessage": "Data not found."}]

    expected = Zone('unit.tests.', [])
    source = YamlProvider(
        'test', join(dirname(__file__), 'config'), escaped_semicolons=False
    )
    source.populate(expected)

    def setUp(self):
        provider = UltraProvider('test', 'testacct', 'user', 'pass')
        self.host = provider._api_base_url

    def test_use_test_changes_base_url(self):
        for use_test, base_url in (
            (False, 'https://api.ultradns.com'),
            (True, 'https://test-api.ultradns.com'),
        ):
            with self.subTest(use_test=use_test):
                provider = UltraProvider(
                    'test', 'account', 'user', 'pass', use_test=use_test
                )
                self.assertEqual(base_url, provider._api_base_url)

                with requests_mock() as mock:
                    mock.post(
                        f'{base_url}/authorization/token',
                        json={'access_token': '123'},
                    )
                    mock.get(f'{base_url}/foo', json={})

                    provider._get('/foo')

                    self.assertEqual(
                        [f'{base_url}/authorization/token', f'{base_url}/foo'],
                        [request.url for request in mock.request_history],
                    )

    def test_login(self):
        path = '/authorization/token'

        # Bad Auth
        with requests_mock() as mock:
            mock.post(
                f'{self.host}{path}',
                status_code=401,
                text='{"errorCode": 60001}',
            )
            provider = UltraProvider(
                'test', 'account', 'user', 'wrongpass', strict_supports=False
            )
            self.assertEqual(0, mock.call_count)
            with self.assertRaises(Exception) as ctx:
                provider._get('/zones')
            self.assertEqual('Unauthorized', str(ctx.exception))
            self.assertEqual(1, mock.call_count)

        # Good Auth
        with requests_mock() as mock:
            headers = {'Content-Type': 'application/x-www-form-urlencoded'}
            mock.post(
                f'{self.host}{path}',
                status_code=200,
                request_headers=headers,
                text='{"token type": "Bearer", "refresh_token": "abc", '
                '"access_token":"123", "expires_in": "3600"}',
            )
            mock.get(
                f'{self.host}/foo',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
                json={},
            )
            provider = UltraProvider(
                'test', 'account', 'user', 'rightpass', strict_supports=False
            )
            self.assertEqual(0, mock.call_count)
            provider._get('/foo')
            self.assertEqual('123', provider._access_token)
            self.assertEqual(
                'Bearer 123', provider._sess.headers['Authorization']
            )
            self.assertEqual(2, mock.call_count)
            expected_payload = (
                "grant_type=password&username=user&" "password=rightpass"
            )
            self.assertEqual(
                parse_qs(mock.request_history[0].text),
                parse_qs(expected_payload),
            )

    @patch('octodns_ultra.sleep')
    def test_rate_limit_retry(self, sleep):
        provider = _get_provider()
        with requests_mock() as mock:
            mock.get(
                f'{self.host}/foo',
                [
                    {'status_code': 429, 'text': 'Rate limited'},
                    {'status_code': 200, 'json': {'ok': True}},
                ],
            )
            self.assertEqual({'ok': True}, provider._get('/foo'))
            self.assertEqual(2, mock.call_count)
            sleep.assert_called_once_with(1)

    def test_invalid_max_retries(self):
        for value in (-1, 1.5, float('nan'), float('inf'), '5', None, True):
            with self.subTest(max_retries=value):
                with self.assertRaisesRegex(
                    ValueError, 'max_retries must be a non-negative integer'
                ):
                    UltraProvider(
                        'test', 'account', 'user', 'pass', max_retries=value
                    )

    @patch('octodns_ultra.sleep')
    def test_rate_limit_retry_exhausted(self, sleep):
        for max_retries, delays in ((0, []), (2, [0.25, 0.5])):
            with self.subTest(max_retries=max_retries):
                sleep.reset_mock()
                provider = UltraProvider(
                    'test',
                    'account',
                    'user',
                    'pass',
                    max_retries=max_retries,
                    retry_backoff=0.25,
                )
                provider._access_token = '123'
                with requests_mock() as mock:
                    mock.get(
                        f'{self.host}/foo', status_code=429, text='Rate limited'
                    )
                    with self.assertRaises(HTTPError) as ctx:
                        provider._get('/foo')
                    self.assertEqual(429, ctx.exception.response.status_code)
                    self.assertEqual(max_retries + 1, mock.call_count)
                    self.assertEqual(
                        [call(delay) for delay in delays], sleep.call_args_list
                    )

    @patch('octodns_ultra.sleep')
    def test_rate_limit_login_and_write(self, sleep):
        provider = UltraProvider('test', 'account', 'user', 'pass')
        with requests_mock() as mock:
            mock.post(
                f'{self.host}/authorization/token',
                [
                    {'status_code': 429, 'text': 'Rate limited'},
                    {'status_code': 200, 'json': {'access_token': '123'}},
                ],
            )
            mock.post(
                f'{self.host}/foo',
                [
                    {'status_code': 429, 'text': 'Rate limited'},
                    {'status_code': 200, 'text': 'done'},
                ],
            )
            self.assertEqual(
                'done',
                provider._post('/foo', json={'value': 1}, json_response=False),
            )
            self.assertEqual(4, mock.call_count)
            self.assertEqual([call(1), call(1)], sleep.call_args_list)
            self.assertEqual(
                [request.json() for request in mock.request_history[2:]],
                [{'value': 1}, {'value': 1}],
            )
            self.assertEqual(
                ['Bearer 123', 'Bearer 123'],
                [
                    request.headers['Authorization']
                    for request in mock.request_history[2:]
                ],
            )

    def test_get_zones(self):
        provider = _get_provider()
        path = '/zones'

        # Test authorization issue
        with requests_mock() as mock:
            mock.get(
                f'{self.host}{path}',
                status_code=400,
                json={
                    "errorCode": 60004,
                    "errorMessage": "Authorization Header required",
                },
            )
            with self.assertRaises(HTTPError) as ctx:
                zones = provider.zones
            self.assertEqual(400, ctx.exception.response.status_code)

        # Test no zones exist error
        with requests_mock() as mock:
            mock.get(
                f'{self.host}{path}',
                status_code=404,
                headers={'Authorization': 'Bearer 123'},
                json=self.empty_body,
            )
            zones = provider.zones
            self.assertEqual(1, mock.call_count)
            self.assertEqual({}, zones)

        # Reset zone cache so they are queried again
        provider._zones = None

        with requests_mock() as mock:
            payload = {
                "cursorInfo": {},
                "zones": [
                    {
                        "properties": {
                            "name": "testzone123.com.",
                            "accountName": "testaccount",
                            "type": "PRIMARY",
                            "dnssecStatus": "UNSIGNED",
                            "status": "ACTIVE",
                            "owner": "user",
                            "resourceRecordCount": 5,
                            "lastModifiedDateTime": "2020-06-19T00:47Z",
                            "valimailMonitor": False,
                        }
                    }
                ],
            }

            mock.get(
                f'{self.host}{path}',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
                json=payload,
            )
            zones = provider.zones
            self.assertEqual(1, mock.call_count)
            self.assertEqual(1, len(zones))
            self.assertEqual(
                {
                    'name': 'testzone123.com.',
                    'valimailMonitor': False,
                    'dnssecStatus': 'UNSIGNED',
                },
                zones['testzone123.com.'],
            )
            zones = provider.list_zones()
            self.assertEqual(1, mock.call_count)
            self.assertEqual(1, len(zones))
            self.assertEqual('testzone123.com.', zones[0])

        # Missing optional zone properties should not break zone loading
        provider._zones = None
        with requests_mock() as mock:
            payload = {
                "cursorInfo": {},
                "zones": [
                    {
                        "properties": {
                            "name": "testzone124.com.",
                            "accountName": "testaccount",
                            "type": "PRIMARY",
                            "status": "ACTIVE",
                            "owner": "user",
                            "resourceRecordCount": 5,
                            "lastModifiedDateTime": "2020-06-19T00:47Z",
                        }
                    }
                ],
            }

            mock.get(
                f'{self.host}{path}',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
                json=payload,
            )
            zones = provider.zones
            self.assertEqual(1, mock.call_count)
            self.assertEqual(1, len(zones))
            self.assertEqual(
                {
                    'name': 'testzone124.com.',
                    'valimailMonitor': None,
                    'dnssecStatus': None,
                },
                zones['testzone124.com.'],
            )

        # Test different paging behavior
        provider._zones = None
        with requests_mock() as mock:
            mock.get(
                f'{self.host}{path}?limit=1000&q=zone_type%3APRIMARY',
                status_code=200,
                json={
                    "cursorInfo": {
                        "next": "em9uZS50ZXN0LjpORVhUCg==",
                        "last": "fjpMQVNU",
                    },
                    "zones": [],
                },
            )
            mock.get(
                f'{self.host}{path}?limit=1000&q=zone_type%3APRIMARY'
                '&cursor=em9uZS50ZXN0LjpORVhUCg==',
                status_code=200,
                json={
                    "cursorInfo": {
                        "first": "OkZJUlNU",
                        "previous": "OlBSRVZJT1VT",
                    },
                    "zones": [],
                },
            )
            zones = provider.zones
            self.assertEqual(2, mock.call_count)

    def test_request(self):
        provider = _get_provider()
        path = '/foo'
        payload = {'a': 1}

        with requests_mock() as mock:
            mock.get(
                f'{self.host}{path}',
                status_code=401,
                headers={'Authorization': 'Bearer 123'},
                json={},
            )
            with self.assertRaises(Exception) as ctx:
                provider._get(path)
            self.assertEqual('Unauthorized', str(ctx.exception))

        # Test all GET patterns
        with requests_mock() as mock:
            mock.get(
                f'{self.host}{path}',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
                json=payload,
            )
            provider._get(path, json=payload)

            mock.get(
                f'{self.host}{path}?a=1',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
            )
            provider._get(path, params=payload, json_response=False)

        # Test all POST patterns
        with requests_mock() as mock:
            mock.post(
                f'{self.host}{path}',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
                json=payload,
            )
            provider._post(path, json=payload)

            mock.post(
                f'{self.host}{path}',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
                text="{'a':1}",
            )
            provider._post(path, data=payload, json_response=False)

        # Test all PUT patterns
        with requests_mock() as mock:
            mock.put(
                f'{self.host}{path}',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
                json=payload,
            )
            provider._put(path, json=payload)

        # Test all PATCH patterns
        with requests_mock() as mock:
            mock.patch(
                f'{self.host}{path}',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
                json=payload,
            )
            provider._patch(path, json=payload)

        # Test all DELETE patterns
        with requests_mock() as mock:
            mock.delete(
                f'{self.host}{path}',
                status_code=200,
                headers={'Authorization': 'Bearer 123'},
            )
            provider._delete(path, json_response=False)

    def test_zone_records(self):
        provider = _get_provider()
        zone_payload = {
            "cursorInfo": {},
            "zones": [
                {
                    "properties": {
                        "name": "octodns1.test.",
                        "valimailMonitor": False,
                        "dnssecStatus": "UNSIGNED",
                    }
                }
            ],
        }

        records_payload = {
            "zoneName": "octodns1.test.",
            "rrSets": [
                {
                    "ownerName": "octodns1.test.",
                    "rrtype": "NS (2)",
                    "ttl": 86400,
                    "rdata": ["ns1.octodns1.test."],
                },
                {
                    "ownerName": "octodns1.test.",
                    "rrtype": "SOA (6)",
                    "ttl": 86400,
                    "rdata": [
                        "pdns1.ultradns.com. phelps.netflix.com. 1 10 10 10 10"
                    ],
                },
            ],
            "resultInfo": {"totalCount": 2, "offset": 0, "returnedCount": 2},
        }

        zone_path = '/zones'
        rec_path = '/zones/octodns1.test./rrsets'
        with requests_mock() as mock:
            mock.get(
                f'{self.host}{zone_path}?limit=1000&q=zone_type%3APRIMARY',
                status_code=200,
                json=zone_payload,
            )
            mock.get(
                f'{self.host}{rec_path}?offset=0&limit=1000',
                status_code=200,
                json=records_payload,
            )

            zone = Zone('octodns1.test.', [])
            self.assertTrue(provider.zone_records(zone))
            self.assertEqual(mock.call_count, 2)

            # Populate the same zone again and confirm cache is hit
            self.assertTrue(provider.zone_records(zone))
            self.assertEqual(mock.call_count, 2)

    def test_populate(self):
        provider = _get_provider()

        # Non-existent zone doesn't populate anything
        with requests_mock() as mock:
            mock.get(ANY, status_code=404, json=self.empty_body)

            zone = Zone('unit.tests.', [])
            provider.populate(zone)
            self.assertEqual(set(), zone.records)

        # re-populating the same non-existent zone uses cache and makes no
        # calls
        again = Zone('unit.tests.', [])
        provider.populate(again)
        self.assertEqual(set(), again.records)

        # Test zones with data
        provider._zones = None
        path = '/zones'
        with requests_mock() as mock:
            with open('tests/fixtures/ultra-zones-page-1.json') as fh:
                mock.get(
                    f'{self.host}{path}?limit=1000&q=zone_type%3APRIMARY',
                    status_code=200,
                    text=fh.read(),
                )
            with open('tests/fixtures/ultra-zones-page-2.json') as fh:
                mock.get(
                    f'{self.host}{path}?limit=1000&q=zone_type%3APRIMARY&'
                    'cursor=b2N0b2RuczE4LnRlc3QuOk5FWFQK',
                    status_code=200,
                    text=fh.read(),
                )
            with open('tests/fixtures/ultra-records-page-1.json') as fh:
                rec_path = '/zones/octodns1.test./rrsets'
                mock.get(
                    f'{self.host}{rec_path}?offset=0&limit=1000',
                    status_code=200,
                    text=fh.read(),
                )
            with open('tests/fixtures/ultra-records-page-2.json') as fh:
                rec_path = '/zones/octodns1.test./rrsets'
                mock.get(
                    f'{self.host}{rec_path}?offset=10&limit=1000',
                    status_code=200,
                    text=fh.read(),
                )

            zone = Zone('octodns1.test.', [])

            self.assertTrue(provider.populate(zone))
            self.assertEqual('octodns1.test.', zone.name)
            self.assertEqual(11, len(zone.records))
            self.assertEqual(4, mock.call_count)

    def test_apply(self):
        provider = _get_provider()

        provider._request = Mock()

        provider._request.side_effect = [
            UltraNoZonesExistException('No Zones'),
            None,  # zone create
        ] + [
            None
        ] * 16  # individual record creates

        # non-existent zone, create everything
        plan = provider.plan(self.expected)
        self.assertEqual(14, len(plan.changes))
        self.assertEqual(14, provider.apply(plan))
        self.assertFalse(plan.exists)

        provider._request.assert_has_calls(
            [
                # created the domain
                call(
                    'POST',
                    '/zones',
                    json={
                        'properties': {
                            'name': 'unit.tests.',
                            'accountName': 'testacct',
                            'type': 'PRIMARY',
                        },
                        'primaryCreateInfo': {
                            'createType': 'NEW',
                            'valimailMonitor': False,
                        },
                    },
                ),
                # Validate multi-ip apex A record is correct
                call(
                    'POST',
                    '/zones/unit.tests./rrsets/A/unit.tests.',
                    json={
                        'ttl': 300,
                        'rdata': ['1.2.3.4', '1.2.3.5'],
                        'profile': {
                            '@context': 'http://schemas.ultradns.com/RDPool.jsonschema',
                            'order': 'FIXED',
                            'description': 'unit.tests.',
                        },
                    },
                ),
                # make sure semicolons are not escaped when sending data
                call(
                    'POST',
                    '/zones/unit.tests./rrsets/TXT/txt.unit.tests.',
                    json={
                        'ttl': 600,
                        'rdata': [
                            'Bah bah black sheep',
                            'have you any wool.',
                            'v=DKIM1;k=rsa;s=email;h=sha256;'
                            'p=A/kinda+of/long/string+with+numb3rs',
                        ],
                    },
                ),
                # make sure we updated NS records instead of trying to create them
                call(
                    'PUT',
                    '/zones/unit.tests./rrsets/NS/unit.tests.',
                    json={'ttl': 3600, 'rdata': ['6.2.3.4.', '7.2.3.4.']},
                ),
            ],
            any_order=True,
        )
        # expected number of total calls
        self.assertEqual(16, provider._request.call_count)

        # Create sample rrset payload to attempt to alter
        with open('tests/fixtures/ultra-records-page-1.json') as fh:
            page1 = json_load(fh)
        with open('tests/fixtures/ultra-records-page-2.json') as fh:
            page2 = json_load(fh)
        mock_rrsets = list()
        mock_rrsets.extend(page1['rrSets'])
        mock_rrsets.extend(page2['rrSets'])

        # Seed a bunch of records into a zone and verify update / delete ops
        provider._request.reset_mock()
        provider._zones = {
            'octodns1.test.': {
                'name': 'octodns1.test.',
                'valimailMonitor': False,
                'dnssecStatus': 'UNSIGNED',
            }
        }
        provider.zone_records = Mock(return_value=mock_rrsets)

        provider._request.side_effect = [None] * 13

        wanted = Zone('octodns1.test.', [])
        wanted.add_record(
            Record.new(
                wanted,
                '',
                {
                    'ttl': 60,  # Change TTL
                    'type': 'A',
                    'value': '5.6.7.8',  # Change number of IPs (3 -> 1)
                },
            )
        )
        wanted.add_record(
            Record.new(
                wanted,
                'txt',
                {
                    'ttl': 3600,
                    'type': 'TXT',
                    'values': [  # Alter TXT value
                        "foobar",
                        "v=spf1 include:mail.server.net ?all",
                    ],
                },
            )
        )

        plan = provider.plan(wanted)
        self.assertEqual(10, len(plan.changes))
        self.assertEqual(10, provider.apply(plan))
        self.assertTrue(plan.exists)

        provider._request.assert_has_calls(
            [
                # Validate multi-ip apex A record replaced with standard A
                call(
                    'PUT',
                    '/zones/octodns1.test./rrsets/A/octodns1.test.',
                    json={'ttl': 60, 'rdata': ['5.6.7.8']},
                ),
                # Make sure TXT value is properly updated
                call(
                    'PUT',
                    '/zones/octodns1.test./rrsets/TXT/txt.octodns1.test.',
                    json={
                        'ttl': 3600,
                        'rdata': [
                            "foobar",
                            "v=spf1 include:mail.server.net ?all",
                        ],
                    },
                ),
                # Confirm a few of the DELETE operations properly occur
                call(
                    'DELETE',
                    '/zones/octodns1.test./rrsets/A/a.octodns1.test.',
                    json_response=False,
                ),
                call(
                    'DELETE',
                    '/zones/octodns1.test./rrsets/AAAA/aaaa.octodns1.test.',
                    json_response=False,
                ),
                call(
                    'DELETE',
                    '/zones/octodns1.test./rrsets/CAA/caa.octodns1.test.',
                    json_response=False,
                ),
                call(
                    'DELETE',
                    '/zones/octodns1.test./rrsets/CNAME/cname.octodns1.test.',
                    json_response=False,
                ),
            ],
            True,
        )

    def test_apply_delete_with_unsupported_rrtype(self):
        provider = _get_provider()
        provider._request = Mock()
        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': False,
                'dnssecStatus': 'UNSIGNED',
            }
        }
        # An unsupported type at the same name as the record to delete
        provider.zone_records = Mock(
            return_value=[
                {
                    'ownerName': 'www.unit.tests.',
                    'rrtype': 'SSHFP (44)',
                    'ttl': 300,
                    'rdata': ['1 1 7491973e5f8b39d5327cd4e08bc81b05f7710b49'],
                },
                {
                    'ownerName': 'www.unit.tests.',
                    'rrtype': 'A (1)',
                    'ttl': 300,
                    'rdata': ['1.2.3.4'],
                },
            ]
        )

        plan = provider.plan(Zone('unit.tests.', []))
        self.assertEqual(1, provider.apply(plan))
        provider._request.assert_called_once_with(
            'DELETE',
            '/zones/unit.tests./rrsets/A/www.unit.tests.',
            json_response=False,
        )

    def test_valimail_managed_dmarc_ignored(self):
        provider = _get_provider()
        provider._valimail = True
        provider._get = Mock(
            return_value={
                'properties': {
                    'valimailMonitor': True,
                    'dnssecStatus': 'UNSIGNED',
                }
            }
        )
        zone = Zone('unit.tests.', [])

        # Verify DMARC is not treated as valimail-managed when rrtype is
        # either known-but-not-managed (A) or unknown to the provider (SPF).
        self.assertFalse(
            provider._is_valimail_managed_rrset(
                zone,
                {
                    'ownerName': '_dmarc.unit.tests.',
                    'rrtype': 'A (1)',
                    'ttl': 300,
                    'rdata': ['1.2.3.4'],
                },
            )
        )
        self.assertFalse(
            provider._is_valimail_managed_rrset(
                zone,
                {
                    'ownerName': '_dmarc.unit.tests.',
                    'rrtype': 'SPF (99)',
                    'ttl': 300,
                    'rdata': ['v=spf1 -all'],
                },
            )
        )

        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': True,
                'dnssecStatus': 'UNSIGNED',
            }
        }
        provider.zone_records = Mock(
            return_value=[
                {
                    'ownerName': '_dmarc.unit.tests.',
                    'rrtype': 'TXT (16)',
                    'ttl': 300,
                    'rdata': [
                        'v=DMARC1; p=none; rua=mailto:dmarc_agg@vali.email'
                    ],
                },
                {
                    'ownerName': 'txt.unit.tests.',
                    'rrtype': 'TXT (16)',
                    'ttl': 300,
                    'rdata': ['hello'],
                },
            ]
        )

        populated = Zone('unit.tests.', [])
        self.assertTrue(provider.populate(populated))
        self.assertEqual(
            {('txt', 'TXT')}, {(r.name, r._type) for r in populated.records}
        )

        # Existing valimail managed DMARC rrsets should not generate a delete.
        provider.zone_records = Mock(
            return_value=[
                {
                    'ownerName': '_dmarc.unit.tests.',
                    'rrtype': 'TXT (16)',
                    'ttl': 300,
                    'rdata': [
                        'v=DMARC1; p=none; rua=mailto:dmarc_agg@vali.email'
                    ],
                }
            ]
        )
        plan = provider.plan(Zone('unit.tests.', []))
        self.assertIsNone(plan)

        # Desired valimail-managed DMARC should not generate a create/update.
        desired = Zone('unit.tests.', [])
        dmarc_record = Record.new(
            desired,
            '_dmarc',
            {
                'ttl': 300,
                'type': 'TXT',
                'values': [
                    'v=DMARC1\\; p=none\\; rua=mailto:dmarc_agg@vali.email'
                ],
            },
        )
        desired.add_record(dmarc_record)
        plan = provider.plan(desired)
        self.assertIsNone(plan)

        provider._valimail = False
        self.assertFalse(provider._is_valimail_managed_record(dmarc_record))

    def test_plan_meta_valimail_monitor(self):
        provider = _get_provider()
        provider._valimail = True

        existing = Zone('unit.tests.', [])
        desired = Zone('unit.tests.', [])

        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': True,
                'dnssecStatus': 'UNSIGNED',
            }
        }
        self.assertIsNone(provider._plan_meta(existing, desired, []))

        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': False,
                'dnssecStatus': 'UNSIGNED',
            }
        }
        self.assertEqual(
            {'valimailMonitor': {'current': False, 'desired': True}},
            provider._plan_meta(existing, desired, []),
        )

        provider._valimail = False
        self.assertIsNone(provider._plan_meta(existing, desired, []))

        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': False,
                'dnssecStatus': 'SIGNED',
            }
        }
        self.assertIsNone(provider._plan_meta(existing, desired, []))

        provider._dnssec = True
        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': False,
                'dnssecStatus': 'UNSIGNED',
            }
        }
        self.assertEqual(
            {'dnssecStatus': {'current': 'UNSIGNED', 'desired': 'SIGNED'}},
            provider._plan_meta(existing, desired, []),
        )

        provider._dnssec = False
        self.assertIsNone(provider._plan_meta(existing, desired, []))

        provider._zones = {}
        self.assertIsNone(provider._plan_meta(existing, desired, []))

    def test_apply_updates_valimail_monitor_from_plan_meta(self):
        provider = _get_provider()
        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': False,
                'dnssecStatus': 'UNSIGNED',
            }
        }
        provider._request = Mock()

        plan = Mock()
        plan.desired = Zone('unit.tests.', [])
        plan.changes = []
        plan.meta = {'valimailMonitor': {'current': False, 'desired': True}}

        provider._apply(plan)

        provider._request.assert_has_calls(
            [
                call(
                    'PATCH',
                    '/zones/unit.tests.',
                    json={'primaryCreateInfo': {'valimailMonitor': True}},
                )
            ]
        )
        self.assertEqual(1, provider._request.call_count)

    def test_gen_data(self):
        provider = _get_provider()
        zone = Zone('unit.tests.', [])

        for name, _type, expected_path, expected_payload, expected_record in (
            # A
            (
                'a',
                'A',
                '/zones/unit.tests./rrsets/A/a.unit.tests.',
                {'ttl': 60, 'rdata': ['1.2.3.4']},
                Record.new(
                    zone, 'a', {'ttl': 60, 'type': 'A', 'values': ['1.2.3.4']}
                ),
            ),
            (
                'a',
                'A',
                '/zones/unit.tests./rrsets/A/a.unit.tests.',
                {
                    'ttl': 60,
                    'rdata': ['1.2.3.4', '5.6.7.8'],
                    'profile': {
                        '@context': 'http://schemas.ultradns.com/RDPool.jsonschema',
                        'order': 'FIXED',
                        'description': 'a.unit.tests.',
                    },
                },
                Record.new(
                    zone,
                    'a',
                    {'ttl': 60, 'type': 'A', 'values': ['1.2.3.4', '5.6.7.8']},
                ),
            ),
            # AAAA
            (
                'aaaa',
                'AAAA',
                '/zones/unit.tests./rrsets/AAAA/aaaa.unit.tests.',
                {'ttl': 60, 'rdata': ['::1']},
                Record.new(
                    zone, 'aaaa', {'ttl': 60, 'type': 'AAAA', 'values': ['::1']}
                ),
            ),
            (
                'aaaa',
                'AAAA',
                '/zones/unit.tests./rrsets/AAAA/aaaa.unit.tests.',
                {
                    'ttl': 60,
                    'rdata': ['::1', '::2'],
                    'profile': {
                        '@context': 'http://schemas.ultradns.com/RDPool.jsonschema',
                        'order': 'FIXED',
                        'description': 'aaaa.unit.tests.',
                    },
                },
                Record.new(
                    zone,
                    'aaaa',
                    {'ttl': 60, 'type': 'AAAA', 'values': ['::1', '::2']},
                ),
            ),
            # CAA
            (
                'caa',
                'CAA',
                '/zones/unit.tests./rrsets/CAA/caa.unit.tests.',
                {
                    'ttl': 60,
                    'rdata': [
                        '0 issue ";"',
                        '0 issue "fakeca.com; cansignhttpexchanges=yes"',
                        '0 issue "foo.com"',
                    ],
                },
                Record.new(
                    zone,
                    'caa',
                    {
                        'ttl': 60,
                        'type': 'CAA',
                        'values': [
                            {'flags': 0, 'tag': 'issue', 'value': ';'},
                            {'flags': 0, 'tag': 'issue', 'value': 'foo.com'},
                            {
                                'flags': 0,
                                'tag': 'issue',
                                'value': 'fakeca.com; cansignhttpexchanges=yes',
                            },
                        ],
                    },
                ),
            ),
            # CNAME
            (
                'cname',
                'CNAME',
                '/zones/unit.tests./rrsets/CNAME/cname.unit.tests.',
                {'ttl': 60, 'rdata': ['netflix.com.']},
                Record.new(
                    zone,
                    'cname',
                    {'ttl': 60, 'type': 'CNAME', 'value': 'netflix.com.'},
                ),
            ),
            # MX
            (
                'mx',
                'MX',
                '/zones/unit.tests./rrsets/MX/mx.unit.tests.',
                {
                    'ttl': 60,
                    'rdata': ['1 mx1.unit.tests.', '1 mx2.unit.tests.'],
                },
                Record.new(
                    zone,
                    'mx',
                    {
                        'ttl': 60,
                        'type': 'MX',
                        'values': [
                            {'preference': 1, 'exchange': 'mx1.unit.tests.'},
                            {'preference': 1, 'exchange': 'mx2.unit.tests.'},
                        ],
                    },
                ),
            ),
            # NS
            (
                'ns',
                'NS',
                '/zones/unit.tests./rrsets/NS/ns.unit.tests.',
                {'ttl': 60, 'rdata': ['ns1.unit.tests.', 'ns2.unit.tests.']},
                Record.new(
                    zone,
                    'ns',
                    {
                        'ttl': 60,
                        'type': 'NS',
                        'values': ['ns1.unit.tests.', 'ns2.unit.tests.'],
                    },
                ),
            ),
            # PTR
            (
                'ptr',
                'PTR',
                '/zones/unit.tests./rrsets/PTR/ptr.unit.tests.',
                {'ttl': 60, 'rdata': ['a.unit.tests.']},
                Record.new(
                    zone,
                    'ptr',
                    {'ttl': 60, 'type': 'PTR', 'value': 'a.unit.tests.'},
                ),
            ),
            # SRV
            (
                '_srv._tcp',
                'SRV',
                '/zones/unit.tests./rrsets/SRV/_srv._tcp.unit.tests.',
                {'ttl': 60, 'rdata': ['10 20 443 target.unit.tests.']},
                Record.new(
                    zone,
                    '_srv._tcp',
                    {
                        'ttl': 60,
                        'type': 'SRV',
                        'values': [
                            {
                                'priority': 10,
                                'weight': 20,
                                'port': 443,
                                'target': 'target.unit.tests.',
                            }
                        ],
                    },
                ),
            ),
            # TXT
            (
                'txt',
                'TXT',
                '/zones/unit.tests./rrsets/TXT/txt.unit.tests.',
                {'ttl': 60, 'rdata': ['abc', 'def']},
                Record.new(
                    zone,
                    'txt',
                    {'ttl': 60, 'type': 'TXT', 'values': ['abc', 'def']},
                ),
            ),
            # ALIAS
            (
                '',
                'ALIAS',
                '/zones/unit.tests./rrsets/APEXALIAS/unit.tests.',
                {'ttl': 60, 'rdata': ['target.unit.tests.']},
                Record.new(
                    zone,
                    '',
                    {'ttl': 60, 'type': 'ALIAS', 'value': 'target.unit.tests.'},
                ),
            ),
        ):
            # Validate path and payload based on record meet expectations
            path, payload = provider._gen_data(expected_record)
            self.assertEqual(expected_path, path)
            self.assertEqual(expected_payload, payload)

            # Use generator for record and confirm the output matches
            rec = provider._record_for(
                zone, name, _type, expected_payload, False
            )
            path, payload = provider._gen_data(rec)
            self.assertEqual(expected_path, path)
            self.assertEqual(expected_payload, payload)

    def test_dnssec_enable(self):
        '''
        Test that a zone with DNSSEC disabled can be enabled
        '''
        provider = _get_provider()
        provider._dnssec = True
        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': False,
                'dnssecStatus': 'UNSIGNED',
            }
        }
        provider._request = Mock()

        plan = Mock()
        plan.desired = Zone('unit.tests.', [])
        plan.changes = []
        plan.meta = {
            'dnssecStatus': {'current': 'UNSIGNED', 'desired': 'SIGNED'}
        }

        provider._apply(plan)

        provider._request.assert_has_calls(
            [call('POST', '/zones/unit.tests./dnssec', json={})]
        )
        self.assertEqual(1, provider._request.call_count)

    def test_dnssec_disable(self):
        '''
        Test that a zone with DNSSEC enabled can be disabled
        '''
        provider = _get_provider()
        provider._dnssec = False
        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': False,
                'dnssecStatus': 'SIGNED',
            }
        }
        provider._request = Mock()

        plan = Mock()
        plan.desired = Zone('unit.tests.', [])
        plan.changes = []
        plan.meta = {
            'dnssecStatus': {'current': 'SIGNED', 'desired': 'UNSIGNED'}
        }

        provider._apply(plan)

        provider._request.assert_has_calls(
            [call('DELETE', '/zones/unit.tests./dnssec', json_response=False)]
        )
        self.assertEqual(1, provider._request.call_count)

    def test_dnssec_enabled_on_zone_creation(self):
        '''
        Test that a zone can be created with DNSSEC enabled.
        DNSSEC cannot be enabled in the zone creation request, so we need to create the zone and then enable DNSSEC in a separate request.
        '''
        provider = _get_provider()
        provider._dnssec = True
        provider._zones = {}
        provider._request = Mock()

        plan = Mock()
        plan.desired = Zone('unit.tests.', [])
        plan.changes = []
        plan.meta = {'dnssecStatus': {'current': None, 'desired': 'SIGNED'}}

        provider._apply(plan)

        provider._request.assert_has_calls(
            [
                call(
                    'POST',
                    '/zones',
                    json={
                        'properties': {
                            'name': 'unit.tests.',
                            'accountName': 'testacct',
                            'type': 'PRIMARY',
                        },
                        'primaryCreateInfo': {
                            'createType': 'NEW',
                            'valimailMonitor': False,
                        },
                    },
                ),
                call('POST', '/zones/unit.tests./dnssec', json={}),
            ]
        )
        self.assertEqual(2, provider._request.call_count)

    def test_dnssec_ignored_when_unmanaged(self):
        '''
        Test that dnssec=None ignores DNSSEC meta changes in apply.
        '''
        provider = _get_provider()
        provider._dnssec = None
        provider._zones = {
            'unit.tests.': {
                'name': 'unit.tests.',
                'valimailMonitor': False,
                'dnssecStatus': 'UNSIGNED',
            }
        }
        provider._request = Mock()

        plan = Mock()
        plan.desired = Zone('unit.tests.', [])
        plan.changes = []
        plan.meta = {
            'dnssecStatus': {'current': 'UNSIGNED', 'desired': 'SIGNED'}
        }

        provider._apply(plan)

        self.assertEqual(0, provider._request.call_count)

    def test_dnssec_unmanaged_on_zone_creation(self):
        '''
        Test that dnssec=None does not manage DNSSEC when creating a zone.
        '''
        provider = _get_provider()
        provider._dnssec = None
        provider._zones = {}
        provider._request = Mock()

        plan = Mock()
        plan.desired = Zone('unit.tests.', [])
        plan.changes = []
        plan.meta = {}

        provider._apply(plan)

        provider._request.assert_has_calls(
            [
                call(
                    'POST',
                    '/zones',
                    json={
                        'properties': {
                            'name': 'unit.tests.',
                            'accountName': 'testacct',
                            'type': 'PRIMARY',
                        },
                        'primaryCreateInfo': {
                            'createType': 'NEW',
                            'valimailMonitor': False,
                        },
                    },
                )
            ]
        )
        self.assertEqual(1, provider._request.call_count)
        self.assertIsNone(provider.zones['unit.tests.']['dnssecStatus'])

    def test_wildcard_name_validation(self):
        valid = ['*', '*.sub', 'a.b', 'sub.a']
        invalid = ['*abc', '*abc.sub', 'hello.*.test', 'a*.sub', 'sub.*']

        def desired_zone(names):
            zone = Zone('unit.tests.', [])
            for name in names:
                zone.add_record(
                    Record.new(
                        zone,
                        name,
                        {'type': 'A', 'ttl': 300, 'value': '1.2.3.4'},
                    ),
                    lenient=True,
                )
            return zone

        # Non-strict: invalid records are dropped
        provider = _get_provider()
        processed = provider._process_desired_zone(
            desired_zone(valid + invalid)
        )
        self.assertEqual(
            sorted(valid), sorted(r.name for r in processed.records)
        )

        # Strict: invalid records raise
        strict = UltraProvider('test', 'testacct', 'user', 'pass')
        for name in invalid:
            with self.assertRaises(SupportsException) as ctx:
                strict._process_desired_zone(desired_zone([name]))
            self.assertIn('leftmost label', str(ctx.exception))
        strict._process_desired_zone(desired_zone(valid))
