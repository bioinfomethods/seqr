from django.core.management import call_command
from django.core.management.base import CommandError

from seqr.models import Sample
from seqr.views.utils.test_utils import AuthenticationTestCase, DifferentDbTransactionSupportMixin

PROJECT_GUID = 'R0004_non_analyst_project'
FAMILY_GUID = 'F000014_14'  # the project's only family with SNV_INDEL WGS entries in the clickhouse_search fixture
SAMPLE_IDS = ['NA21234', 'NA21654', 'NA21987']


class RegisterClickhouseDatasetTest(DifferentDbTransactionSupportMixin, AuthenticationTestCase):
    fixtures = ['users', '1kg_project', 'reference_data', 'clickhouse_search']
    databases = '__all__'

    @staticmethod
    def _register(*args):
        call_command('register_clickhouse_dataset', PROJECT_GUID, 'WGS', 'SNV_INDEL', '--skip-notifications', *args)

    @staticmethod
    def _samples(**kwargs):
        return Sample.objects.filter(
            individual__family__project__guid=PROJECT_GUID, sample_type='WGS', dataset_type='SNV_INDEL', **kwargs,
        ).order_by('sample_id')

    def test_run_id(self):
        with self.assertRaises(CommandError) as e:
            self._register('--run-id', 'run_1')
        self.assertEqual(str(e.exception), '--run-id needs --family-guids: the families loaded in that run')

        # Only the given families' samples are read from ClickHouse.
        with self.assertRaises(CommandError) as e:
            self._register('--run-id', 'run_1', '--family-guids', 'F000012_12')
        self.assertEqual(str(e.exception), 'No samples found in ClickHouse for this project families F000012_12')
        self.assertFalse(self._samples().exists())

        self._register('--run-id', 'run_1', '--family-guids', FAMILY_GUID)
        first = list(self._samples().values('guid', 'sample_id', 'is_active', 'data_source', 'loaded_date'))
        self.assertListEqual([s['sample_id'] for s in first], SAMPLE_IDS)
        self.assertTrue(all(s['is_active'] and s['data_source'] == 'run_1' for s in first))

        # Registering the same run again changes nothing.
        self._register('--run-id', 'run_1', '--family-guids', FAMILY_GUID)
        self.assertListEqual(
            list(self._samples().values('guid', 'sample_id', 'is_active', 'data_source', 'loaded_date')), first,
        )

        # A reload from another run gets new, active records loaded now; the earlier run's are made inactive.
        self._register('--run-id', 'run_2', '--family-guids', FAMILY_GUID)
        active = self._samples(is_active=True)
        self.assertListEqual([s.sample_id for s in active], SAMPLE_IDS)
        self.assertSetEqual({s.data_source for s in active}, {'run_2'})
        self.assertTrue(all(s.guid not in {f['guid'] for f in first} for s in active))
        self.assertTrue(all(s.loaded_date > max(f['loaded_date'] for f in first) for s in active))
        self.assertListEqual(
            sorted(self._samples(is_active=False).values_list('guid', flat=True)), sorted(f['guid'] for f in first),
        )

        # Without a run ID the samples' records are now ambiguous, so registration refuses.
        with self.assertRaises(CommandError) as e:
            self._register()
        self.assertEqual(
            str(e.exception),
            'Samples with Sample records from more than one run: NA21234, NA21654, NA21987. '
            'Pass --run-id (and --family-guids) to register a load of them.',
        )

    def test_without_run_id(self):
        # Unchanged behaviour: every sample of the project in ClickHouse, matched on sample ID alone.
        self._register()
        samples = list(self._samples().values('guid', 'is_active', 'data_source', 'loaded_date'))
        self.assertEqual(len(samples), 3)
        self.assertTrue(all(s['is_active'] and s['data_source'] is None for s in samples))

        self._register()
        self.assertListEqual(list(self._samples().values('guid', 'is_active', 'data_source', 'loaded_date')), samples)
