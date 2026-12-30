import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, Mock

import instance_queue as registry
import gpushare_monitor as monitor
import one_time_start as worker
import web_actions as ops
import start_monitor as sm
import update_token as tokens


def config():
    cfg = json.loads((Path(__file__).resolve().parents[1] / 'config.my-instance.example.json').read_text())
    cfg['target'].update(instance_id='Ifirst', machine_id='MACHdemo')
    return cfg


def record(instance):
    if instance == 'Imissing':
        raise sm.SafetyError('exact_instance_missing_or_duplicated')
    return dict(instanceId=instance, machineId='MACHdemo', deleted=0, unit=1,
                machine=dict(gpuName='4090-48G', gpuMemory='48 GB', vmType='docker'),
                skuName='payg', payType='postpaid', status='stop', isPending=0)


def market(source):
    row = dict(machineId='MACHdemo', gpuName='4090-48G', gpuNum=8, gpuUsed=7,
               status=1, isOnline=True, regionName='test', skuList=[
                   dict(skuName='payg', status=1, enable=1)])
    return dict(status=0, data=dict(list=[row], total=1))


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for stub in [patch.object(sm,'ROOT',root), patch.object(sm,'GRANT',root/'grant'),
                     patch.object(ops,'CONFIG',root/'config'), patch.object(ops,'ENV',root/'.env'),
                     patch.object(ops,'control'), patch.object(ops,'unit_state',return_value='inactive'),
                     patch.object(sm,'refresh_environment'), patch.object(worker.CloudAPI,'instance',side_effect=record),
                     patch.object(ops.subprocess,'run')]:
            stub.start()
            self.addCleanup(stub.stop)
        ops.subprocess.run.return_value.returncode = 0
        ops.save_state(ops.CONFIG, config())

    def cfg(self):
        return ops.load_state(ops.CONFIG)

    def save(self, instance, previous='', queued='1', machine='', rev=None):
        return ops.execute(dict(action='save',previous=previous,instance=instance,machine=machine,
                                queued=queued,alias='test',revision=rev or registry.revision(self.cfg())))

    def delete(self, instance):
        return ops.execute(dict(action='delete', previous=instance, revision=registry.revision(self.cfg())))

    def arm(self, instance):
        return ops.execute(dict(action='arm',instance=instance,revision=registry.revision(self.cfg()),
                                confirm='START',price='3',when='now',
                                version=ops.version(ops.load_state(sm.GRANT),ops.target(instance))))

    def test_shared_host_and_invalid_records(self):
        self.save('Isecond')
        self.save('Imissing')
        self.save('Iwrong', machine='MACHwrong')
        self.assertRaises(ops.Refused, self.save, 'Isecond')
        cfg = self.cfg()
        self.assertEqual(len(monitor.target_configs(cfg)),2)
        self.assertEqual(len(cfg['saved_instances']),2)
        self.assertTrue(all(row.get('issue') for row in cfg['saved_instances']))
        self.assertEqual(registry.gpu_label(registry.find(cfg,'Isecond')),'4090 · 48 GB')
        self.assertEqual(worker.selected_config(cfg,ops.target('Isecond'))['target']['instance_id'],'Isecond')
        self.assertRaises(worker.SafetyError,worker.selected_config,cfg,
                          dict(ops.target('Isecond'),instance_id='Iwrong'))
        self.save('Icorrect','Iwrong')
        self.assertEqual(len(monitor.target_configs(self.cfg())),3)
        self.assertEqual(ops.CONFIG.stat().st_mode & 0o777,0o600)
        ops.control.assert_not_called()

    def test_wrong_edit_preserves_good_row_and_rejects_stale_data(self):
        version=registry.revision(self.cfg())
        self.assertRaises(ops.Refused,self.save,'Ifirst','Ifirst','1','MACHwrong')
        self.assertEqual(self.cfg(),config())
        self.save('Isecond')
        self.assertRaises(ops.Refused,self.save,'Ianother',rev=version)
        self.assertEqual(len(registry.rows(self.cfg())),2)

    def test_no_implicit_target_after_removing_last(self):
        self.save('Ifirst','Ifirst','0','MACHdemo')
        cfg=self.cfg()
        self.assertEqual(monitor.target_configs(cfg),[])
        probe=Mock()
        previous={'imap_last_uid':123,'target_states':{'old':{}}}
        state,_=monitor.cycle_many(cfg,previous,probe=probe)
        probe.assert_not_called()
        self.assertEqual(state['last_status'],'empty')
        self.assertEqual(state['imap_last_uid'],123)
        self.assertEqual(state['target_states'],{})
        self.delete('Ifirst')
        self.assertNotIn('Ifirst',str(self.cfg()))
        self.save('Ithird')
        self.assertEqual(ops.target()['instance_id'],'Ithird')

    def test_promotion_and_guard(self):
        self.save('Isecond',queued='0')
        self.arm('Isecond')
        grant=ops.load_state(sm.GRANT)
        self.assertTrue(registry.find(self.cfg(),'Isecond')['queued'])
        self.assertEqual(grant['instance_id'],'Isecond')
        self.assertRaises(ops.Refused,self.delete,'Isecond')
        self.assertRaises(ops.Refused,self.save,'Isecond','Isecond','0')
        self.delete('Ifirst')
        self.assertEqual(worker.selected_config(self.cfg(),grant)['target']['instance_id'],'Isecond')
        ops.execute(dict(action='cancel',confirm='CANCEL',version=ops.version(grant,ops.target('Isecond'))))
        self.assertTrue(registry.find(self.cfg(),'Isecond')['queued'])

    def test_promotion_rollback(self):
        self.save('Isecond',queued='0')
        old=self.cfg()
        ops.control.side_effect=OSError()
        self.assertRaises(ops.Refused,self.arm,'Isecond')
        self.assertEqual(old,self.cfg())
        self.assertFalse(ops.active(ops.load_state(sm.GRANT)))

    def test_independent_health_and_host_dedup(self):
        self.save('Isecond')
        cfg=self.cfg()
        probe=Mock(side_effect=market)
        sent=Mock()
        with patch.object(monitor,'inventory_instance',return_value=monitor.InventoryInstance('stop')):
            state,_=monitor.cycle_many(cfg,{},probe=probe,notify=sent)
        self.assertEqual(len(state['target_states']),2)
        self.assertEqual(state['free_gpus'],1)
        self.assertEqual(sent.call_count,1)
        self.assertEqual(probe.call_count,1)
        def stale(item,now):
            if item['target']['instance_id']=='Ifirst':
                raise monitor.BindingError()
            return monitor.InventoryInstance('stop')
        sent.reset_mock()
        with patch.object(monitor,'inventory_instance',side_effect=stale):
            state,_=monitor.cycle_many(cfg,{},probe=probe,notify=sent)
        self.assertEqual(sent.call_count,1)
        self.assertEqual(state['last_status'],'available')
        self.assertEqual(state['healthy_targets'],1)
        self.assertTrue(any(s.get('binding_error') for s in state['target_states'].values()))

    def test_legacy_migration_preserves_dedup_and_imap(self):
        cfg=config()
        key=monitor.legacy_signature(cfg)
        previous=dict(imap_last_uid=7,target_states={key:dict(signature=key,alerted=True)})
        with patch.object(monitor,'inventory_instance',return_value=monitor.InventoryInstance('stop')):
            state,_=monitor.cycle_many(cfg,previous,probe=market,notify=lambda *a:self.fail('duplicate'))
        self.assertEqual(state['imap_last_uid'],7)
        self.assertTrue(state['target_states'][monitor.target_signature(cfg)]['alerted'])

    def test_empty_queue_still_checks_token(self):
        self.delete('Ifirst')
        ops.ENV.write_text('GPUSHARE_READ_AUTHORIZATION="Bearer old"\n')
        with patch.object(tokens,'fetch_json') as market_read, patch.object(worker.CloudAPI,'read') as read:
            read.side_effect=monitor.AuthenticationError()
            self.assertRaises(tokens.InstanceAuthError,tokens.update,ops.ENV,ops.CONFIG,'test')
            self.assertIn('Bearer old',ops.ENV.read_text())
            market_read.assert_called_once()
            read.side_effect=None
            read.return_value={'list':[]}
            tokens.update(ops.ENV,ops.CONFIG,'verified')
            self.assertIn('Bearer verified',ops.ENV.read_text())

    def test_stale_target_cannot_block_account_verified_by_another(self):
        self.save('Isecond')
        ops.ENV.write_text('GPUSHARE_READ_AUTHORIZATION="Bearer old"\n')
        with patch.object(tokens,'fetch_json'), patch.object(tokens,'inventory_instance') as read:
            read.side_effect=[monitor.BindingError(),monitor.BindingError()]
            self.assertRaises(tokens.InstanceReadError,tokens.update,ops.ENV,ops.CONFIG,'wrong')
            self.assertIn('Bearer old',ops.ENV.read_text())
            read.side_effect=[monitor.BindingError(),monitor.InventoryInstance('running')]
            tokens.update(ops.ENV,ops.CONFIG,'verified')
            self.assertIn('Bearer verified',ops.ENV.read_text())

    def test_outage_allows_removal_but_never_new_enrollment(self):
        with patch.object(worker.CloudAPI, 'instance', side_effect=monitor.AuthenticationError()):
            self.save('Ifirst','Ifirst','0','MACHdemo')
            row=registry.find(self.cfg(),'Ifirst')
            self.assertFalse(row['queued'])
            self.assertIn('issue', row)
            self.assertRaises(ops.Refused,self.save,'Iother')
        self.save('Ifirst','Ifirst','1','MACHdemo')
        self.assertNotIn('issue',registry.find(self.cfg(),'Ifirst'))
