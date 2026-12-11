import copy
import unittest
from unittest.mock import patch
import nbt
import test_nbt as existing

class MetadataPreservationTests(unittest.TestCase):
    def level(self):
        return {'Data':{'LevelName':'Existing world','WorldGenSettings':existing.GeneratorTests().fixture(),
            'Time':nbt.NBTNumber(4,1000),'DayTime':nbt.NBTNumber(4,2000),
            'LastPlayed':nbt.NBTNumber(4,100000),'rainTime':nbt.NBTNumber(3,300),
            'thunderTime':nbt.NBTNumber(3,400),'SpawnX':nbt.NBTNumber(3,12),
            'GameRules':{'keepInventory':'false'},'UnknownMod':{'progress':nbt.NBTNumber(4,4)}}}

    def evidence(self, level=None, chunk=None):
        level=self.level() if level is None else level
        chunk=existing.PreservationTests().chunk() if chunk is None else chunk
        def read(path,**kwargs):
            value=copy.deepcopy(level)
            if not kwargs.get('typed'):
                def plain(x):
                    if isinstance(x,nbt.NBTNumber):return x.value
                    if isinstance(x,dict):return {k:plain(v) for k,v in x.items()}
                    if isinstance(x,list):return [plain(v) for v in x]
                    return x
                value=plain(value)
            return value
        with patch.object(nbt,'read',side_effect=read),patch.object(nbt,'chunks',side_effect=lambda world,directory='region': [('region/r.0.0.mca',0,chunk)] if directory=='region' else []),patch.object(nbt,'auxiliary_files',return_value={}),patch.object(nbt.Path,'glob',return_value=[]):
            return nbt.fingerprint('/not-used-by-this-pure-fixture')

    def test_clock_is_part_of_stopped_identity_even_when_normal_tick_is_allowed_in_copy(self):
        level=self.level();before=self.evidence(level)
        for name in ('Time','DayTime'):level['Data'][name].value+=1
        level['Data']['LastPlayed'].value+=100
        for name in ('rainTime','thunderTime'):level['Data'][name].value-=1
        after=self.evidence(level)
        self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))
        nbt.compare(before,after)

    def test_spawn_rules_unknown_mod_state_and_numeric_types_remain_strict(self):
        before=self.evidence()
        for key,new in [('SpawnX',nbt.NBTNumber(3,13)),('GameRules',{'keepInventory':'true'}),
                        ('UnknownMod',{'progress':nbt.NBTNumber(4,5)}),('SpawnX',nbt.NBTNumber(4,12))]:
            level=self.level();level['Data'][key]=new
            after=self.evidence(level)
            with self.subTest(key=key):
                self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))
                with self.assertRaises(RuntimeError):nbt.compare(before,after)

    def test_biome_change_cannot_hide_behind_unchanged_blocks(self):
        chunk=existing.PreservationTests().chunk()
        chunk['sections'][0]['biomes']={'palette':['minecraft:plains']}
        before=self.evidence(chunk=chunk)
        chunk['sections'][0]['biomes']['palette']=['minecraft:desert']
        after=self.evidence(chunk=chunk)
        self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))
        with self.assertRaises(RuntimeError):nbt.compare(before,after)

    def test_scheduled_block_and_fluid_tick_loss_or_change_is_rejected(self):
        for kind in ('block_ticks','fluid_ticks'):
            chunk=existing.PreservationTests().chunk()
            row={'i':'minecraft:water','x':nbt.NBTNumber(3,1),'y':nbt.NBTNumber(3,2),
                 'z':nbt.NBTNumber(3,3),'t':nbt.NBTNumber(3,20),'p':nbt.NBTNumber(3,0)}
            chunk[kind]=nbt.NBTList([row],element_kind=10)
            before=self.evidence(chunk=chunk)
            for changed in (nbt.NBTList([],element_kind=10),nbt.NBTList([dict(row,t=nbt.NBTNumber(3,21))],element_kind=10)):
                chunk[kind]=changed;after=self.evidence(chunk=chunk)
                with self.subTest(kind=kind,changed=changed):
                    self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))
                    with self.assertRaises(RuntimeError):nbt.compare(before,after)

    def test_loaded_scheduled_ticks_keep_absolute_due_time(self):
        for kind in ('block_ticks', 'fluid_ticks'):
            chunk=existing.PreservationTests().chunk()
            chunk['LastUpdate']=nbt.NBTNumber(4,900)
            row={'i':'minecraft:water','x':nbt.NBTNumber(3,1),'y':nbt.NBTNumber(3,2),
                 'z':nbt.NBTNumber(3,3),'t':nbt.NBTNumber(3,24),'p':nbt.NBTNumber(3,0)}
            chunk[kind]=nbt.NBTList([row],element_kind=10)
            chunk['fluid_ticks' if kind=='block_ticks' else 'block_ticks']=nbt.NBTList([],element_kind=0)
            level=self.level();before=self.evidence(level,chunk)
            level['Data']['Time'].value+=1;level['Data']['DayTime'].value+=1
            level['Data']['rainTime'].value-=1;level['Data']['thunderTime'].value-=1
            chunk['LastUpdate'].value=1001;row['t'].value=23
            after=self.evidence(level,chunk)
            nbt.compare(before,after)
            self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))
            for field,value in [('t',nbt.NBTNumber(3,22)),('t',nbt.NBTNumber(4,23)),
                                ('i','minecraft:lava'),('p',nbt.NBTNumber(3,1))]:
                bad=copy.deepcopy(chunk);bad[kind][0][field]=value
                with self.subTest(kind=kind,field=field),self.assertRaises(RuntimeError):
                    nbt.compare(before,self.evidence(level,bad))

    def test_unknown_level_root_data_is_not_omitted(self):
        level=self.level();level['mod_root']={'value':nbt.NBTNumber(4,1)}
        before=self.evidence(level);level['mod_root']['value'].value=2;after=self.evidence(level)
        self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))
        with self.assertRaises(RuntimeError):nbt.compare(before,after)

    def test_only_exact_structory_load_reschedule_is_tolerated(self):
        level=self.level()
        event={'Name':'structory_towers:fix_pillager','Callback':{'Name':'structory_towers:fix_pillager','Type':'minecraft:function'},'TriggerTime':nbt.NBTNumber(4,1065)}
        level['Data']['ScheduledEvents']=nbt.NBTList([event],element_kind=10)
        before=self.evidence(level)
        event['TriggerTime'].value=1069
        after=self.evidence(level)
        nbt.compare(before,after)
        self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))
        event['TriggerTime'].value=1070
        with self.assertRaises(RuntimeError):nbt.compare(before,self.evidence(level))
        event['TriggerTime'].value=1069;event['Callback']['Type']='unknown:function'
        with self.assertRaises(RuntimeError):nbt.compare(before,self.evidence(level))
        level['Data']['ScheduledEvents']=nbt.NBTList([],element_kind=10)
        with self.assertRaises(RuntimeError):nbt.compare(before,self.evidence(level))

    def test_biome_palette_reordering_keeps_every_cell(self):
        chunk=existing.PreservationTests().chunk()
        chunk['sections'][0]['biomes']={'palette':['minecraft:plains','minecraft:desert'],'data':[-6148914691236517206]}
        before=self.evidence(chunk=chunk)
        chunk['sections'][0]['biomes']={'palette':['minecraft:desert','minecraft:plains'],'data':[6148914691236517205]}
        after=self.evidence(chunk=chunk)
        nbt.compare(before,after)
        chunk['sections'][0]['biomes']['data'][0]=0
        with self.assertRaises(RuntimeError):nbt.compare(before,self.evidence(chunk=chunk))

    def test_unknown_chunk_mod_metadata_is_preserved(self):
        chunk=existing.PreservationTests().chunk()
        chunk['mod:attachments']={'progress':nbt.NBTNumber(4,3)}
        before=self.evidence(chunk=chunk)
        chunk['mod:attachments']['progress'].value=4
        after=self.evidence(chunk=chunk)
        with self.assertRaises(RuntimeError):nbt.compare(before,after)
        self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))

    def test_inhabited_time_and_light_arrays_cannot_be_reset(self):
        chunk=existing.PreservationTests().chunk()
        chunk['InhabitedTime']=nbt.NBTNumber(4,7000)
        chunk['sections'][0]['BlockLight']=bytes([7]*2048)
        chunk['sections'][0]['SkyLight']=bytes([15]*2048)
        before=self.evidence(chunk=chunk)
        for field in ('InhabitedTime','BlockLight','SkyLight'):
            changed=copy.deepcopy(chunk)
            if field=='InhabitedTime':changed[field]=nbt.NBTNumber(4,0)
            else:changed['sections'][0][field]=bytes(2048)
            with self.subTest(field=field):
                with self.assertRaises(RuntimeError):nbt.compare(before,self.evidence(chunk=changed))

    def test_last_update_may_only_advance_to_the_copy_world_clock(self):
        chunk=existing.PreservationTests().chunk();chunk['LastUpdate']=nbt.NBTNumber(4,900)
        before=self.evidence(chunk=chunk)
        level=self.level();level['Data']['Time'].value=1001
        for value in (0,901,1002):
            chunk['LastUpdate'].value=value
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError):nbt.compare(before,self.evidence(level,chunk))
        chunk['LastUpdate'].value=1001
        after=self.evidence(level,chunk)
        nbt.compare(before,after)
        self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))
        missing=copy.deepcopy(chunk);del missing['LastUpdate']
        with self.assertRaises(RuntimeError):nbt.compare(before,self.evidence(level,missing))
        wrong_type=copy.deepcopy(chunk);wrong_type['LastUpdate']=nbt.NBTNumber(3,1001)
        with self.assertRaises(RuntimeError):nbt.compare(before,self.evidence(level,wrong_type))

    def skylight_fixture(self):
        chunk=existing.PreservationTests().chunk()
        chunk['isLightOn']=nbt.NBTNumber(1,1)
        chunk['sections'].extend([{'Y':nbt.NBTNumber(1,2),'SkyLight':bytes([255])*2048},
                                  {'Y':nbt.NBTNumber(1,3)}])
        return chunk

    def test_only_redundant_full_skylight_in_open_air_may_be_omitted(self):
        chunk=self.skylight_fixture();before=self.evidence(chunk=chunk)
        del chunk['sections'][1]['SkyLight']
        after=self.evidence(chunk=chunk)
        nbt.compare(before,after)
        self.assertNotEqual(nbt.preservation_digest(before),nbt.preservation_digest(after))

    def test_skylight_alias_must_not_hide_darkness_occlusion_or_disabled_light(self):
        for condition in ('dark','higher_block','higher_dark_light','disabled','unknown_field'):
            chunk=self.skylight_fixture()
            if condition=='higher_block':chunk['sections'][2]['block_states']={'palette':[{'Name':'minecraft:stone'}]}
            if condition=='higher_dark_light':chunk['sections'][2]['SkyLight']=bytes(2048)
            if condition=='disabled':chunk['isLightOn']=nbt.NBTNumber(1,0)
            if condition=='unknown_field':chunk['sections'][1]['mod:progress']=nbt.NBTNumber(4,5)
            before=self.evidence(chunk=chunk)
            if condition=='dark':chunk['sections'][1]['SkyLight']=bytes(2048)
            else:del chunk['sections'][1]['SkyLight']
            if condition=='unknown_field':chunk['sections'][1]['mod:progress'].value=0
            with self.subTest(condition=condition):
                with self.assertRaises(RuntimeError):nbt.compare(before,self.evidence(chunk=chunk))
