import copy
import nbt
import unittest
from unittest.mock import patch
import struct
import stat
import io
import zlib
import gzip
import tempfile
from pathlib import Path
from types import SimpleNamespace
from nbt import (canonical_worldgen, compare, fingerprint, block_state_digest,
                 preservation_digest, loads, _canonical_nbt, NBTList, NBTNumber,
                 entity_chunk_evidence, auxiliary_files, chunks)

class GeneratorTests(unittest.TestCase):
    def fixture(self):
        r={'biome':'quark:glimmering_weald','parameters':{'depth':[1.03,1.1],'offset':0}}
        return {'seed':123,'dimensions':{'minecraft:overworld':{'generator':{'type':'minecraft:noise','biome_source':{'biomes':[r]}}}}}
    def test_exact_repeat_is_reported_without_hiding_new_generation_rule(self):
        a=self.fixture();b=copy.deepcopy(a);q=b['dimensions']['minecraft:overworld']['generator']['biome_source']['biomes'];q.append(copy.deepcopy(q[0]))
        x,xd=canonical_worldgen(a);y,yd=canonical_worldgen(b)
        self.assertEqual(x,y);self.assertEqual(xd['minecraft:overworld'],0);self.assertEqual(yd['minecraft:overworld'],1)
        q[-1]['parameters']['depth']=[1.03,1.2]
        self.assertNotEqual(canonical_worldgen(a)[0],canonical_worldgen(b)[0])
    def test_seed_and_new_biome_stay_strict(self):
        a=self.fixture();b=copy.deepcopy(a);b['seed']=456
        self.assertNotEqual(canonical_worldgen(a)[0],canonical_worldgen(b)[0])
    def test_distinct_biome_rule_order_is_not_normalized(self):
        a=self.fixture()
        rules=a['dimensions']['minecraft:overworld']['generator']['biome_source']['biomes']
        other=copy.deepcopy(rules[0]);other['biome']='other:tie';rules.append(other)
        b=copy.deepcopy(a)
        b['dimensions']['minecraft:overworld']['generator']['biome_source']['biomes'].reverse()
        self.assertNotEqual(canonical_worldgen(a)[0],canonical_worldgen(b)[0])
        b=copy.deepcopy(a);b['dimensions']['minecraft:overworld']['generator']['biome_source']['biomes'][0]['biome']='other:new'
        self.assertNotEqual(canonical_worldgen(a)[0],canonical_worldgen(b)[0])

class PreservationTests(unittest.TestCase):
    def chunk(self):
        return {'xPos':0,'zPos':0,'sections':[{'Y':0,'block_states':{
            'palette':[{'Name':'minecraft:stone'}]}}],
            'block_entities':[{'id':'minecraft:chest','x':1,'y':5,'z':1,
                'Items':[{'Slot':0,'id':'minecraft:diamond','count':12,
                          'components':{'minecraft:custom_name':'Family chest'}}]},
                {'id':'mod:storage','x':2,'y':5,'z':1,
                 'mod_data':{'tank':{'fluid':'mod:oil','amount':32000},
                             'storage':{'encoded':bytes([1,2,3]),'slots':[1,2,3]}}}]}

    def mobile_chunk(self):
        def entity(name,identity):
            return {'id':name,'UUID':NBTList([0,0,0,identity],kind=11),
                    'Pos':NBTList([NBTNumber(6,1.0),NBTNumber(6,65.0),NBTNumber(6,1.0)],element_kind=6),
                    'Motion':NBTList([NBTNumber(6,0.0)]*3,element_kind=6)}
        villager=entity('minecraft:villager',1)
        villager['Offers']={'Recipes':[{'buy':{'id':'minecraft:emerald','count':3},'sell':{'id':'minecraft:bread','count':1}}]}
        pet=entity('minecraft:wolf',2);pet['Owner']=NBTList([1,2,3,4],kind=11)
        cart=entity('minecraft:chest_minecart',3)
        cart['Items']=NBTList([{'Slot':NBTNumber(1,0),'id':'minecraft:diamond',
                              'count':NBTNumber(3,12),'components':{'mod:payload':bytes([1,2,3])}}],element_kind=10)
        return {'DataVersion':NBTNumber(3,3955),'Position':NBTList([0,0],kind=11),
                'Entities':NBTList([villager,pet,cart],element_kind=10)}

    def evidence(self,chunk=None,*,entity_chunk=None,files=None,extra_entity_chunks=()):
        if chunk is None:chunk=self.chunk()
        entity_regions=[] if entity_chunk is None else [('entities/r.0.0.mca',0,entity_chunk)]
        entity_regions+=list(extra_entity_chunks)
        def regions(world,directory='region'):
            return [('region/r.0.0.mca',0,chunk)] if directory=='region' else entity_regions
        with patch('nbt.read',return_value={'Data':{'LevelName':'Existing family world',
                'WorldGenSettings':GeneratorTests().fixture()}}), \
             patch('nbt.chunks',side_effect=regions), \
             patch('nbt.auxiliary_files',return_value={} if files is None else files), \
             patch('nbt.Path.glob',return_value=[]):
            return fingerprint('/not-used-by-this-pure-fixture')

    def pack(self,indices,size):
        bits=max(4,(size-1).bit_length());per_long=64//bits
        longs=[0]*((4096+per_long-1)//per_long)
        for pos,index in enumerate(indices):longs[pos//per_long]|=index<<((pos%per_long)*bits)
        return [v-(1<<64) if v>=(1<<63) else v for v in longs]

    def test_existing_ordinary_block_change_rejected(self):
        before=self.evidence();chunk=self.chunk()
        states=chunk['sections'][0]['block_states']
        states['palette'].append({'Name':'minecraft:gold_block'})
        indices=[0]*4096;indices[1537]=1
        states['data']=self.pack(indices,2)
        with self.assertRaisesRegex(RuntimeError,'sections=.*region/r.0.0.mca:0@0'):
            compare(before,self.evidence(chunk))

    def test_chest_items_loss_and_components_change_rejected(self):
        for mutate in (lambda entity:entity.update(Items=[]),
                       lambda entity:entity['Items'][0].update(count=11),
                       lambda entity:entity['Items'][0]['components'].update({'minecraft:custom_name':'Changed'})):
            with self.subTest(mutation=mutate):
                chunk=self.chunk();mutate(chunk['block_entities'][0])
                with self.assertRaisesRegex(RuntimeError,'block_entities=.*1,5,1'):
                    compare(self.evidence(),self.evidence(chunk))

    def test_modded_storage_content_change_rejected(self):
        chunk=self.chunk()
        chunk['block_entities'][1]['mod_data']['storage']['encoded']=bytes([1,2])
        with self.assertRaisesRegex(RuntimeError,'block_entities=.*2,5,1'):
            compare(self.evidence(),self.evidence(chunk))
        chunk=self.chunk();chunk['block_entities'][1]['mod_data']['tank']['amount']=0
        with self.assertRaises(RuntimeError):compare(self.evidence(),self.evidence(chunk))

    def test_palette_reordering_padded_longs_and_properties_are_semantic(self):
        # 17 entries need 5-bit indices, 12 per long; index 12 must start
        # a new long instead of being decoded across a long boundary.
        palette=[{'Name':'mod:block_'+str(i),'Properties':{'mode':str(i)}} for i in range(17)]
        indices=[pos%17 for pos in range(4096)]
        first={'Y':0,'block_states':{'palette':palette,'data':self.pack(indices,17)}}
        reordered={'Y':0,'block_states':{'palette':copy.deepcopy(list(reversed(palette))),
                                      'data':self.pack([16-i for i in indices],17)}}
        self.assertEqual(block_state_digest(first),block_state_digest(reordered))
        before_chunk=self.chunk();before_chunk['sections']=[first]
        after_chunk=self.chunk();after_chunk['sections']=[reordered]
        self.assertTrue(compare(self.evidence(before_chunk),self.evidence(after_chunk))['existing_block_states_unchanged'])
        reordered['block_states']['palette'][0]['Properties']['mode']='changed'
        self.assertNotEqual(block_state_digest(first),block_state_digest(reordered))

    def test_uniform_palette_and_implicit_air_are_equivalent(self):
        implicit={'Y':0}
        explicit={'Y':0,'block_states':{'palette':[{'Name':'minecraft:air'}],
                                      'data':[0]*256}}
        self.assertEqual(block_state_digest(implicit),block_state_digest(explicit))

    def test_bad_packed_states_or_inventory_nbt_fail_closed(self):
        for states in ({'palette':[]},
                       {'palette':[{'Name':'minecraft:stone'},{'Name':'minecraft:air'}]},
                       {'palette':[{'Name':'minecraft:stone'},{'Name':'minecraft:air'}],'data':[0]},
                       {'palette':[{'Name':'minecraft:stone'},{'Name':'minecraft:air'}],'data':[2]*256},
                       {'palette':[{'Name':'minecraft:stone'}],'unknown_field':[]},
                       {'palette':[{'Name':'minecraft:stone','Properties':{'lit':1}}]}):
            with self.subTest(states=states):
                with self.assertRaises(ValueError):block_state_digest({'Y':0,'block_states':states})
        # A declared item compound list with no complete compound is corrupt.
        corrupt=b'\x0a\x00\x00'+b'\x09\x00\x05Items\x0a'+struct.pack('>i',1)
        with self.assertRaises(ValueError):loads(corrupt,typed=True)
        with self.assertRaises(ValueError):loads(b'\x0a\x00\x00\x00trailing')
        with self.assertRaises(ValueError):loads(b'\x0a\x00\x00\x03\x00\x01x'+struct.pack('>i',1)+b'\x03\x00\x01x'+struct.pack('>i',2)+b'\x00')

    def test_modified_utf8_inventory_names_decode_without_replacement(self):
        encoded=bytes.fromhex('41c080eda0bdedb880')
        root=b'\x0a\x00\x00\x08\x00\x04name'+struct.pack('>H',len(encoded))+encoded+b'\x00'
        self.assertEqual(loads(root)['name'],'A\x00\U0001f600')
        malformed=b'\x0a\x00\x00\x08\x00\x04name\x00\x01\xff\x00'
        with self.assertRaises(ValueError):loads(malformed)

    def test_block_entity_all_nbt_types_and_field_values_remain_strict(self):
        def number(kind,fmt,value):
            return loads(b'\x0a\x00\x00'+bytes([kind])+b'\x00\x01n'+struct.pack('>'+fmt,value)+b'\x00',typed=True)
        self.assertNotEqual(_canonical_nbt(number(1,'b',1)),_canonical_nbt(number(3,'i',1)))
        self.assertNotEqual(_canonical_nbt({'data':bytes([1])}),_canonical_nbt({'data':[1]}))
        chunk=self.chunk();chunk['block_entities'][1]['tickCounter']=1
        with self.assertRaises(RuntimeError):compare(self.evidence(),self.evidence(chunk))

    def test_missing_sections_and_entities_reported_and_new_existing_chunk_content_rejected(self):
        for field in ('sections','block_entities'):
            chunk=self.chunk();chunk[field]=[]
            with self.subTest(field=field):
                with self.assertRaisesRegex(RuntimeError,field):compare(self.evidence(),self.evidence(chunk))
        chunk=self.chunk();chunk['sections'].append({'Y':1})
        with self.assertRaises(RuntimeError):compare(self.evidence(),self.evidence(chunk))
        chunk=self.chunk();chunk['block_entities'].append({'id':'mod:new','x':3,'y':5,'z':1})
        with self.assertRaises(RuntimeError):compare(self.evidence(),self.evidence(chunk))

    def test_duplicate_positions_and_ambiguous_format_rejected(self):
        chunk=self.chunk();chunk['sections'].append(copy.deepcopy(chunk['sections'][0]))
        with self.assertRaises(ValueError):self.evidence(chunk)
        chunk=self.chunk();chunk['block_entities'].append(copy.deepcopy(chunk['block_entities'][0]))
        with self.assertRaises(ValueError):self.evidence(chunk)
        chunk=self.chunk();chunk['xPos']=1
        with self.assertRaises(ValueError):self.evidence(chunk)
        chunk=self.chunk();chunk['block_entities']={}
        with self.assertRaises(ValueError):self.evidence(chunk)

    def test_preservation_digest_survives_roundtrip_and_only_excludes_duplicate_metadata(self):
        import json
        before=self.evidence();after=json.loads(json.dumps(before))
        self.assertEqual(preservation_digest(before),preservation_digest(after))
        after['duplicate_biome_entries']={'minecraft:overworld':123}
        self.assertEqual(preservation_digest(before),preservation_digest(after))
        compare(before,after)
        after['players']['existing.dat']='changed'
        self.assertNotEqual(preservation_digest(before),preservation_digest(after))
        with self.assertRaises(RuntimeError):compare(before,after)
        after=self.evidence();after['worldgen']['seed']=456
        with self.assertRaises(RuntimeError):compare(before,after)
        with self.assertRaises(ValueError):preservation_digest({'format':1})

    def test_wholly_new_chunks_reported_but_affect_checkpoint_digest(self):
        before=self.evidence();after=copy.deepcopy(before)
        key='region/r.0.0.mca:1';after['chunks'].append(key)
        after['sections'][key]={'0':block_state_digest({'Y':0})}
        after['block_entities'][key]={}
        after['chunk_metadata'][key]=nbt.chunk_metadata({'sections':[{'Y':0}],'block_entities':[]})
        self.assertEqual(compare(before,after)['generated_chunks_added'],[key])
        self.assertNotEqual(preservation_digest(before),preservation_digest(after))
        after=copy.deepcopy(before);after['chunks']=[];after['sections']={};after['block_entities']={};after['chunk_metadata']={}
        with self.assertRaisesRegex(RuntimeError,'chunks disappeared'):compare(before,after)


    def test_villager_pet_or_cart_removal_rejected_and_changes_stopped_digest(self):
        before=self.evidence(entity_chunk=self.mobile_chunk())
        for index in range(3):
            chunk=self.mobile_chunk();chunk['Entities'].pop(index)
            after=self.evidence(entity_chunk=chunk)
            with self.subTest(entity=index):
                with self.assertRaisesRegex(RuntimeError,'entities=.*entities/r.0.0.mca:0@'):
                    compare(before,after)
                self.assertNotEqual(preservation_digest(before),preservation_digest(after))
        with self.assertRaisesRegex(RuntimeError,'entity_chunks'):
            compare(before,self.evidence())
        self.assertNotEqual(preservation_digest(before),preservation_digest(self.evidence()))

    def test_minecart_items_components_and_pet_ownership_remain_strict(self):
        before=self.evidence(entity_chunk=self.mobile_chunk())
        for change in ('items','components','owner','type','motion'):
            chunk=self.mobile_chunk()
            if change=='items':chunk['Entities'][2]['Items'].clear()
            elif change=='components':chunk['Entities'][2]['Items'][0]['components']['mod:payload']=bytes([1])
            elif change=='owner':chunk['Entities'][1]['Owner'][0]=99
            elif change=='type':chunk['Entities'][0]['id']='mod:other'
            elif change=='motion':chunk['Entities'][0]['Motion'][0]=NBTNumber(6,0.25)
            after=self.evidence(entity_chunk=chunk)
            with self.subTest(change=change):
                with self.assertRaisesRegex(RuntimeError,'entities='):compare(before,after)
                self.assertNotEqual(preservation_digest(before),preservation_digest(after))

    def test_entity_top_level_order_is_semantic_but_unknown_metadata_is_strict(self):
        chunk=self.mobile_chunk();before=self.evidence(entity_chunk=chunk)
        chunk['Entities'].reverse();after=self.evidence(entity_chunk=chunk)
        self.assertEqual(preservation_digest(before),preservation_digest(after))
        self.assertEqual(compare(before,after)['existing_entities_unchanged'],3)
        chunk['mod:unknown_durable_field']={'value':bytes([1,2,3])}
        changed=self.evidence(entity_chunk=chunk)
        with self.assertRaisesRegex(RuntimeError,'entity_chunks='):compare(before,changed)
        self.assertNotEqual(preservation_digest(before),preservation_digest(changed))

    def test_passenger_uuid_and_full_inventory_preserved(self):
        chunk=self.mobile_chunk();passenger=chunk['Entities'].pop(2)
        chunk['Entities'][0]['Passengers']=NBTList([passenger],element_kind=10)
        before=self.evidence(entity_chunk=chunk)
        self.assertEqual(compare(before,before)['existing_entities_unchanged'],3)
        chunk['Entities'][0]['Passengers'][0]['Items'].clear()
        after=self.evidence(entity_chunk=chunk)
        with self.assertRaisesRegex(RuntimeError,'entities='):compare(before,after)
        self.assertNotEqual(preservation_digest(before),preservation_digest(after))

    def test_invalid_entity_positions_uuids_types_and_lists_fail_closed(self):
        for invalid in ('position_missing','position_wrong_slot','position_wrong_kind','version',
                        'uuid_missing','uuid_length','uuid_wrong_kind','uuid_duplicate','id','pos','passengers','entities'):
            chunk=self.mobile_chunk();entity=chunk['Entities'][0]
            if invalid=='position_missing':del chunk['Position']
            elif invalid=='position_wrong_slot':chunk['Position'][0]=1
            elif invalid=='position_wrong_kind':chunk['Position']=NBTList([0,0],element_kind=3)
            elif invalid=='version':chunk['DataVersion']=NBTNumber(1,1)
            elif invalid=='uuid_missing':del entity['UUID']
            elif invalid=='uuid_length':entity['UUID'].pop()
            elif invalid=='uuid_wrong_kind':entity['UUID']=NBTList([0,0,0,1],kind=12)
            elif invalid=='uuid_duplicate':chunk['Entities'].append(copy.deepcopy(entity))
            elif invalid=='id':entity['id']='invalid type'
            elif invalid=='pos':entity['Pos'][0]=NBTNumber(6,float('nan'))
            elif invalid=='passengers':entity['Passengers']={}
            elif invalid=='entities':chunk['Entities']={}
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):self.evidence(entity_chunk=chunk)
        chunk=self.mobile_chunk();chunk['Entities'][0]['mod:unsupported']=object()
        with self.assertRaises(ValueError):self.evidence(entity_chunk=chunk)
        duplicate=self.mobile_chunk();duplicate['Position'][0]=1
        with self.assertRaisesRegex(ValueError,'Duplicate entity UUID across chunks'):
            self.evidence(entity_chunk=self.mobile_chunk(),extra_entity_chunks=[('entities/r.0.0.mca',1,duplicate)])

    def test_progress_files_changed_removed_or_added_rejected_and_change_stopped_digest(self):
        files={'ftbteams/team.snbt':{'size':15,'sha256':'a'*64},
               'ftbquests/quest.snbt':{'size':16,'sha256':'b'*64},
               'advancements/player.json':{'size':17,'sha256':'c'*64},
               'stats/player.json':{'size':18,'sha256':'d'*64},
               'data/mod_storage.dat':{'size':19,'sha256':'e'*64},
               'unknown_mod/opaque.bin':{'size':20,'sha256':'f'*64}}
        before=self.evidence(files=files)
        for path in files:
            for change in ('content','size','removed'):
                changed=copy.deepcopy(files)
                if change=='content':changed[path]['sha256']='0'*64
                elif change=='size':changed[path]['size']+=1
                else:del changed[path]
                after=self.evidence(files=changed)
                with self.subTest(path=path,change=change):
                    with self.assertRaisesRegex(RuntimeError,'files='):compare(before,after)
                    self.assertNotEqual(preservation_digest(before),preservation_digest(after))
        added=copy.deepcopy(files);added['new_mod/progress.dat']={'size':1,'sha256':'1'*64}
        with self.assertRaises(RuntimeError):compare(before,self.evidence(files=added))

    def test_entity_attribute_map_order_and_full_yaw_turn_are_semantic(self):
        chunk=self.mobile_chunk();e=chunk['Entities'][0]
        e['attributes']=NBTList([{'id':'minecraft:health','base':NBTNumber(6,20.0)},
                                 {'id':'minecraft:speed','base':NBTNumber(6,0.2)}],element_kind=10)
        e['Rotation']=NBTList([NBTNumber(5,-543.369873046875),NBTNumber(5,20.0)],element_kind=5)
        before=self.evidence(entity_chunk=chunk)
        e['attributes'].reverse();e['Rotation'][0]=NBTNumber(5,-183.369873046875)
        after=self.evidence(entity_chunk=chunk)
        self.assertEqual(preservation_digest(before),preservation_digest(after))
        compare(before,after)
        for field in ('yaw','pitch','attribute','duplicate'):
            changed=copy.deepcopy(chunk);target=changed['Entities'][0]
            if field=='yaw':target['Rotation'][0]=NBTNumber(5,-182.369873046875)
            elif field=='pitch':target['Rotation'][1]=NBTNumber(5,21.0)
            elif field=='attribute':target['attributes'][0]['base']=NBTNumber(6,0.3)
            else:target['attributes'].append(copy.deepcopy(target['attributes'][0]))
            with self.subTest(field=field),self.assertRaises((RuntimeError,ValueError)):
                compare(before,self.evidence(entity_chunk=changed))

    def test_only_empty_vanilla_raid_clock_is_volatile(self):
        def name(s):
            b=s.encode();return struct.pack('>H',len(b))+b
        def integer(k,v):return b'\x03'+name(k)+struct.pack('>i',v)
        def raw(tick,next_id=1,active=False):
            raids=b'\x09'+name('Raids')+b'\x0a'+struct.pack('>i',int(active))
            if active:raids+=integer('Id',99)+b'\x00'
            return (b'\x0a\x00\x00'+integer('DataVersion',3955)+b'\x0a'+name('data')+
                    integer('NextAvailableID',next_id)+integer('Tick',tick)+raids+b'\x00\x00')
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);p=root/'data/raids.dat';p.parent.mkdir()
            p.write_bytes(gzip.compress(raw(100),mtime=0));before=auxiliary_files(root)
            p.write_bytes(gzip.compress(raw(101),mtime=0));self.assertEqual(before,auxiliary_files(root))
            p.write_bytes(gzip.compress(raw(101,2),mtime=0));self.assertNotEqual(before,auxiliary_files(root))
            p.write_bytes(gzip.compress(raw(100,active=True),mtime=0));active=auxiliary_files(root)
            p.write_bytes(gzip.compress(raw(101,active=True),mtime=0));self.assertNotEqual(active,auxiliary_files(root))

    def test_poi_padding_is_semantic_but_all_record_contents_stay_strict(self):
        def record(version):
            key=b'DataVersion'
            raw=b'\x0a\x00\x00\x03'+struct.pack('>H',len(key))+key+struct.pack('>i',version)+b'\x00'
            payload=struct.pack('>I',len(raw)+1)+b'\x03'+raw
            header=bytearray(8192);header[:4]=struct.pack('>I',(2<<8)|1)
            return bytes(header)+payload
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);p=root/'poi/r.0.0.mca';p.parent.mkdir()
            data=record(3955);p.write_bytes(data);before=auxiliary_files(root)
            p.write_bytes(data+b'\x00'*((-len(data))%4096));self.assertEqual(before,auxiliary_files(root))
            p.write_bytes(record(3956));self.assertNotEqual(before,auxiliary_files(root))
            p.write_bytes(b'bad region')
            with self.assertRaises(ValueError):auxiliary_files(root)

    def test_only_redundant_modernfix_cache_aliases_may_be_added(self):
        name='mfix_stronghold_cache_v2.nbt'
        original={name:{'kind':'mfix-cache','entries':{'a'*64:'c'*64}}}
        before=self.evidence(files=original)
        redundant=copy.deepcopy(original);redundant[name]['entries']['b'*64]='c'*64
        after=self.evidence(files=redundant);compare(before,after)
        self.assertNotEqual(preservation_digest(before),preservation_digest(after))
        for change in ('remove','different','unknown-path'):
            changed=copy.deepcopy(redundant)
            if change=='remove':del changed[name]['entries']['a'*64]
            elif change=='different':changed[name]['entries']['b'*64]='d'*64
            else:
                other='unknown_mod/cache.nbt'
                changed={other:changed[name]};before=self.evidence(files={other:original[name]})
            with self.subTest(change=change),self.assertRaises(RuntimeError):
                compare(before,self.evidence(files=changed))

    def test_petroleum_region_map_order_retains_coordinates_and_all_payloads(self):
        from nbt import auxiliary_semantics
        value={'DataVersion':NBTNumber(3,3955),'data':{'regions':NBTList([
            {'x':NBTNumber(3,-1),'z':NBTNumber(3,-2),'oil':NBTNumber(3,123)},
            {'x':NBTNumber(3,0),'z':NBTNumber(3,0),'oil':NBTNumber(3,456)}],element_kind=10)}}
        def evidence(v):
            with patch('nbt._read_typed',return_value=copy.deepcopy(v)):
                return auxiliary_semantics(Path('/unused/file.dat'),'data/ImmersivePetroleum-ReservoirRegions.dat')
        before=evidence(value);value['data']['regions'].reverse();self.assertEqual(before,evidence(value))
        value['data']['regions'][0]['oil']=NBTNumber(3,455);self.assertNotEqual(before,evidence(value))
        value['data']['regions'].append(copy.deepcopy(value['data']['regions'][0]))
        with self.assertRaises(ValueError):evidence(value)

    def test_minecolonies_leaf_map_order_preserves_full_progress_and_rejects_ambiguity(self):
        from nbt import auxiliary_semantics
        path='data/minecolonies_colony_manager.dat'
        value={'DataVersion':NBTNumber(3,3955),'data':{'minecolonies':{'colonymanager':{
            'colonies':NBTList([{'citizens':NBTNumber(3,7)}],element_kind=10),
            'compatabilityManager':{'tagSapLeaves':NBTList([
                {'Name':'minecraft:nether_wart_block','stack':{'id':'minecraft:crimson_fungus','count':NBTNumber(3,1)}},
                {'Name':'minecraft:warped_wart_block','stack':{'id':'minecraft:warped_fungus','count':NBTNumber(3,1)}}],element_kind=10)}}}}}
        def records(v):return v['data']['minecolonies']['colonymanager']['compatabilityManager']['tagSapLeaves']
        def evidence(v,name=path):
            with patch('nbt._read_typed',return_value=copy.deepcopy(v)):
                return auxiliary_semantics(Path('/unused/file.dat'),name)
        before=evidence(value);self.assertIsNotNone(before)
        records(value).reverse();self.assertEqual(before,evidence(value))
        for change in ('count','components','unknown-entry','colony','unknown-root','properties','remove'):
            changed=copy.deepcopy(value);rows=records(changed)
            if change=='count':rows[0]['stack']['count']=NBTNumber(3,2)
            elif change=='components':rows[0]['stack']['components']={'minecraft:custom_name':'Family'}
            elif change=='unknown-entry':rows[0]['unknown']=NBTNumber(1,1)
            elif change=='colony':changed['data']['minecolonies']['colonymanager']['colonies'][0]['citizens']=NBTNumber(3,6)
            elif change=='unknown-root':changed['unknown']='strict'
            elif change=='properties':rows[0]['Properties']={'axis':'x'}
            else:rows.pop()
            with self.subTest(change=change):self.assertNotEqual(before,evidence(changed))
        for change in ('duplicate-name','duplicate-item','missing-name','wrong-list-type','unknown-schema'):
            changed=copy.deepcopy(value);rows=records(changed)
            if change=='duplicate-name':rows[1]['Name']=rows[0]['Name']
            elif change=='duplicate-item':rows[1]['stack']['id']=rows[0]['stack']['id']
            elif change=='missing-name':del rows[0]['Name']
            elif change=='wrong-list-type':rows.element_kind=8
            else:del changed['data']['minecolonies']['colonymanager']['compatabilityManager']
            with self.subTest(change=change),self.assertRaises(ValueError):evidence(changed)
        self.assertIsNone(evidence(value,'data/other_colony_manager.dat'))

    def test_auxiliary_file_inventory_exempts_only_explicit_semantic_or_volatile_files(self):
        root=Path('/not-used-by-this-pure-fixture')
        names=['level.dat','level.dat_old','session.lock','region/r.0.0.mca','entities/r.0.0.mca',
               'DIM-1/region/r.-1.0.mca','dimensions/mod/moon/entities/r.0.0.mca',
               'poi/r.0.0.mca','ftbteams/team.snbt','ftbquests/quest.snbt','data/map_0.dat',
               'stats/player.json','advancements/player.json','unknown_mod/blob.bin',
               'unknown_mod/level.dat_old','unknown_mod/session.lock','level.dat_new','playerdata/uuid.dat']
        paths=[root/name for name in names]
        kept=set(names)-{'level.dat','level.dat_old','session.lock','region/r.0.0.mca','entities/r.0.0.mca',
                         'DIM-1/region/r.-1.0.mca','dimensions/mod/moon/entities/r.0.0.mca'}
        def status(path):return SimpleNamespace(st_mode=stat.S_IFREG|0o600,st_size=123)
        with patch('nbt.Path.rglob',return_value=paths), \
             patch('nbt.Path.lstat',status),patch('nbt.Path.stat',status), \
             patch('nbt.auxiliary_semantics',return_value=None), \
             patch('nbt.digest',return_value='a'*64):
            result=auxiliary_files(root)
        self.assertEqual(set(result),kept)
        self.assertTrue(all(record=={'size':123,'sha256':'a'*64} for record in result.values()))
        for mode in (stat.S_IFLNK,stat.S_IFIFO,stat.S_IFSOCK):
            with self.subTest(mode=mode),patch('nbt.Path.rglob',return_value=[root/'data/unexpected']), \
                 patch('nbt.Path.lstat',return_value=SimpleNamespace(st_mode=mode)):
                with self.assertRaises(ValueError):auxiliary_files(root)

    def test_special_world_files_rejected_before_any_contents_are_read(self):
        root=Path('/not-used-by-this-pure-fixture')
        for name in ('level.dat','playerdata/uuid.dat','entities/r.0.0.mca','data/mod.dat'):
            with self.subTest(name=name),patch('nbt.Path.rglob',return_value=[root/name]), \
                 patch('nbt.Path.is_symlink',return_value=False), \
                 patch('nbt.Path.lstat',return_value=SimpleNamespace(st_mode=stat.S_IFIFO)), \
                 patch('nbt.read',side_effect=AssertionError('Should not read a special file')):
                with self.assertRaisesRegex(ValueError,'Non-regular'):fingerprint(root)

    def test_entity_region_bytes_decode_and_corruption_is_never_skipped(self):
        def name(value):
            value=value.encode();return struct.pack('>H',len(value))+value
        def string(key,value):return b'\x08'+name(key)+name(value)
        raw=(b'\x0a\x00\x00'+b'\x03'+name('DataVersion')+struct.pack('>i',3955)+
             b'\x0b'+name('Position')+struct.pack('>iii',2,0,0)+
             b'\x09'+name('Entities')+b'\x0a'+struct.pack('>i',1)+
             string('id','minecraft:chest_minecart')+
             b'\x0b'+name('UUID')+struct.pack('>iiiii',4,0,0,0,3)+
             b'\x09'+name('Pos')+b'\x06'+struct.pack('>i',3)+struct.pack('>ddd',1.,65.,1.)+
             b'\x09'+name('Items')+b'\x0a'+struct.pack('>i',1)+
             b'\x01'+name('Slot')+b'\x00'+string('id','minecraft:diamond')+
             b'\x03'+name('count')+struct.pack('>i',12)+b'\x00\x00\x00')
        root=Path('/not-used-by-this-pure-fixture');path=root/'entities/r.0.0.mca'
        def region(raw,kind=2):
            compressed=zlib.compress(raw)
            payload=struct.pack('>I',len(compressed)+1)+bytes([kind])+compressed
            return struct.pack('>I',513)+bytes(8188)+payload+bytes(4096-len(payload))
        def read_region(blob):
            with patch('nbt.Path.rglob',return_value=[path]) as glob, \
                 patch('nbt.Path.lstat',return_value=SimpleNamespace(st_mode=stat.S_IFREG)), \
                 patch('nbt.Path.stat',return_value=SimpleNamespace(st_size=len(blob))), \
                 patch('nbt.Path.open',side_effect=lambda *args:io.BytesIO(blob)):
                decoded=list(chunks(root,'entities'))
                glob.assert_called_once_with('entities/*.mca')
                return decoded
        decoded=read_region(region(raw));self.assertEqual(len(decoded),1)
        # Observed in native 1.21.1 region files: the final payload reaches EOF
        # exactly, with no trailing padding for the rest of its allocated sector.
        unpadded=region(raw)[:8192+5+len(zlib.compress(raw))]
        self.assertEqual(entity_chunk_evidence(*read_region(unpadded)[0]),entity_chunk_evidence(*decoded[0]))
        with self.assertRaises((ValueError,zlib.error)):read_region(unpadded[:-1])
        oversized=bytearray(unpadded);oversized[:4]=struct.pack('>I',514)
        with self.assertRaises(ValueError):read_region(bytes(oversized))
        record=entity_chunk_evidence(*decoded[0])
        self.assertEqual(record['entities']['0'*31+'3']['id'],'minecraft:chest_minecart')
        entity=decoded[0][2]['Entities'][0]
        self.assertEqual(entity['Items'][0]['count'].value,12)
        for blob in (region(raw[:-1]),region(raw,kind=0x82),b'bad header'):
            with self.subTest(blob_length=len(blob)):
                with self.assertRaises((ValueError,zlib.error)):read_region(blob)

    def test_old_or_incomplete_preservation_formats_fail_closed(self):
        before=self.evidence()
        for version in (2,4,5):
            before['format']=version
            with self.assertRaises(ValueError):preservation_digest(before)
        for field in ('entity_chunks','auxiliary_files','level_metadata','chunk_metadata'):
            before=self.evidence();del before[field]
            with self.subTest(field=field):
                with self.assertRaises((ValueError,KeyError)):preservation_digest(before)


if __name__=='__main__':unittest.main()
