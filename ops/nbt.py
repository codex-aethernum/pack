"""Bounded read-only NBT/region inspection for preservation evidence."""
import gzip
import io
import copy
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import stat
import zlib
from world import digest


LIMIT = 64 * 1024 * 1024
FINGERPRINT_FORMAT = 7
_BLOCK_STATE_CACHE = {}
_BLOCK_STATE_CACHE_LIMIT = 65536


class NBTNumber:
    """Keep numeric tag types for lossless block-entity evidence."""
    def __init__(self, kind, value):
        self.kind, self.value = kind, value


class NBTList(list):
    def __init__(self, values=(), *, kind=9, element_kind=None):
        super().__init__(values)
        self.kind, self.element_kind = kind, element_kind


def loads(raw, *, typed=False):
    stream=io.BytesIO(raw)
    def take(n):
        if n<0 or n>LIMIT: raise ValueError('NBT size bound')
        data=stream.read(n)
        if len(data)!=n: raise ValueError('Truncated NBT')
        return data
    def number(fmt): return struct.unpack('>'+fmt,take(struct.calcsize('>'+fmt)))[0]
    def text():
        # Java NBT uses modified UTF-8 (NUL and UTF-16 surrogate pairs).
        # Decode without replacement so distinct item names cannot collapse.
        encoded=take(number('H')).replace(b'\xc0\x80',b'\x00')
        decoded=encoded.decode('utf-8',errors='surrogatepass')
        return decoded.encode('utf-16-le',errors='surrogatepass').decode('utf-16-le',errors='surrogatepass')
    def value(kind,depth=0):
        if depth>64: raise ValueError('NBT nesting bound')
        if kind in (1,2,3,4,5,6):
            v=number({1:'b',2:'h',3:'i',4:'q',5:'f',6:'d'}[kind])
            if isinstance(v,float) and not math.isfinite(v):raise ValueError('Non-finite NBT number')
            return NBTNumber(kind,v) if typed else v
        if kind==7:return take(number('i'))
        if kind==8:return text()
        if kind==9:
            sub=number('B');count=number('i')
            if count<0 or count>4_000_000 or sub>12 or (sub==0 and count):raise ValueError('NBT list bound/type')
            result=[value(sub,depth+1) for _ in range(count)]
            return NBTList(result,element_kind=sub) if typed else result
        if kind==10:
            result={}
            while True:
                sub=number('B')
                if sub==0:return result
                name=text()
                if name in result:raise ValueError('Duplicate NBT compound key: '+name)
                result[name]=value(sub,depth+1)
        if kind in (11,12):
            count=number('i');fmt='i' if kind==11 else 'q';size=4 if kind==11 else 8
            if count<0:raise ValueError('NBT array bound')
            data=take(count*size)
            result=list(struct.unpack('>'+str(count)+fmt,data))
            return NBTList(result,kind=kind) if typed else result
        raise ValueError('Unknown NBT tag')
    root=number('B');text()
    if root!=10:raise ValueError('NBT root must be a compound')
    result=value(root)
    if stream.read(1):raise ValueError('Trailing NBT data')
    return result


def read(path, *, typed=False):
    with gzip.open(path,'rb') as stream:raw=stream.read(LIMIT+1)
    if len(raw)>LIMIT:raise ValueError('NBT file bound')
    return loads(raw, typed=typed)


def _decompress(data, kind):
    if kind==3:
        raw=data
    elif kind in (1,2):
        decoder=zlib.decompressobj(31 if kind==1 else 15)
        raw=decoder.decompress(data,LIMIT+1)
        if len(raw)>LIMIT or decoder.unconsumed_tail:raise ValueError('Chunk NBT bound')
        if not decoder.eof or decoder.unused_data:raise ValueError('Invalid compressed chunk')
    else:
        # External .mcc chunks and unknown compression must never be skipped.
        raise ValueError('Unsupported region compression')
    if len(raw)>LIMIT:raise ValueError('Chunk NBT bound')
    return raw


def _region_records(path, *, allow_empty=False):
    if not stat.S_ISREG(path.lstat().st_mode):raise ValueError('Region must be a regular file')
    if not re.fullmatch(r'r\.-?\d+\.-?\d+\.mca',path.name):raise ValueError('Invalid region filename')
    with path.open('rb') as stream:
        header=stream.read(8192)
        if not header and allow_empty:return
        if len(header)!=8192:raise ValueError('Truncated region')
        length=path.stat().st_size
        occupied=set()
        for index in range(1024):
            entry=int.from_bytes(header[index*4:index*4+4],'big')
            offset,sectors=entry>>8,entry&255
            if not entry:continue
            # Native 1.21.1 saves can end at the last compressed record,
            # without zero-padding its final sector. Require its allocated
            # sectors to fit the rounded file size; actual record bytes and
            # compressed-stream EOF are checked strictly below.
            if offset<2 or not sectors or offset+sectors>(length+4095)//4096:
                raise ValueError('Invalid region allocation')
            allocation=set(range(offset,offset+sectors))
            if occupied&allocation:raise ValueError('Overlapping region chunks')
            occupied.update(allocation)
            stream.seek(offset*4096)
            raw_size,raw_kind=stream.read(4),stream.read(1)
            if len(raw_size)!=4 or len(raw_kind)!=1:raise ValueError('Truncated region record')
            size=struct.unpack('>I',raw_size)[0]
            kind=raw_kind[0]
            if size<1 or size>sectors*4096-4:raise ValueError('Region size bound')
            data=stream.read(size-1)
            if len(data)!=size-1:raise ValueError('Truncated chunk')
            yield index,loads(_decompress(data,kind),typed=True)


def chunks(world, directory='region'):
    if directory not in ('region','entities'):raise ValueError('Unsupported region directory')
    for path in sorted(Path(world).rglob(directory+'/*.mca')):
        for index,record in _region_records(path):
            yield path.relative_to(world).as_posix(),index,record


def _plain(value):
    if isinstance(value,NBTNumber):return value.value
    return value


def _integer(value, context):
    value=_plain(value)
    if type(value) is not int:raise ValueError('Expected integer '+context)
    return value


def _canonical_nbt(value):
    """Unambiguous complete NBT content, including arrays and numeric tag types.

    No ticking fields are exempted: unexplained inventory/machine changes fail
    validation and need investigation before a narrower exception can be justified.
    Compound ordering is immaterial; list ordering and every value remain strict.
    """
    if isinstance(value,NBTNumber):return ['number',value.kind,_canonical_nbt(value.value)]
    if isinstance(value,dict):return ['compound',[[k,_canonical_nbt(v)] for k,v in sorted(value.items())]]
    if isinstance(value,NBTList):return ['array',value.kind,value.element_kind,[_canonical_nbt(v) for v in value]]
    if isinstance(value,list):return ['list',[_canonical_nbt(v) for v in value]]
    if isinstance(value,bytes):return ['byte_array',value.hex()]
    if isinstance(value,str):return ['string',value]
    if type(value) is int:return ['integer',value]
    if type(value) is float and math.isfinite(value):return ['float',value.hex()]
    raise ValueError('Unsupported NBT value in preservation evidence')


def _json_digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def _entity_content(entity):
    """Normalize only observed serialization aliases, retaining every field."""
    entity=copy.deepcopy(entity)
    attributes=entity.get('attributes')
    if isinstance(attributes,list):
        ids=[a.get('id') if isinstance(a,dict) else None for a in attributes]
        if any(not isinstance(i,str) for i in ids) or len(set(ids))!=len(ids):
            raise ValueError('Ambiguous entity attribute map')
        attributes.sort(key=lambda a:a['id'])
    rotation=entity.get('Rotation')
    if (isinstance(rotation,NBTList) and rotation.kind==9 and rotation.element_kind==5
            and len(rotation)==2 and isinstance(rotation[0],NBTNumber) and rotation[0].kind==5):
        # Native load wraps yaw by 360 degrees; pitch and all other motion stay strict.
        rotation[0]=NBTNumber(5,rotation[0].value%360.0)
    if 'Passengers' in entity:
        entity['Passengers'][:]=[_entity_content(p) for p in entity['Passengers']]
    return entity


def block_state_digest(section):
    """Hash the actual 4096 states, independent of palette order/unused entries.

    Minecraft 1.21 uses padded longs: an index never crosses a long boundary.
    Absent block_states is the format's implicit uniform air section.
    """
    states=section.get('block_states',{'palette':[{'Name':'minecraft:air'}]})
    if not isinstance(states,dict) or set(states)-{'palette','data'}:raise ValueError('Invalid block_states compound')
    palette=states.get('palette')
    if not isinstance(palette,list) or not 1<=len(palette)<=4096:raise ValueError('Invalid block palette')
    canonical=[]
    for state in palette:
        if not isinstance(state,dict) or set(state)-{'Name','Properties'}:raise ValueError('Invalid block state')
        name=state.get('Name');props=state.get('Properties',{})
        if not isinstance(name,str) or not re.fullmatch(r'[a-z0-9_.-]+:[a-z0-9_./-]+',name):raise ValueError('Invalid block name')
        if not isinstance(props,dict) or any(not isinstance(k,str) or not isinstance(v,str) for k,v in props.items()):raise ValueError('Invalid block properties')
        canonical.append(bytes.fromhex(_json_digest({'Name':name,'Properties':props})))
    bits=max(4,(len(palette)-1).bit_length())
    per_long=64//bits
    data=states.get('data')
    if len(palette)==1 and (data is None or data==[]):return hashlib.sha256(canonical[0]*4096).hexdigest()
    if not isinstance(data,list) or len(data)!=(4096+per_long-1)//per_long:raise ValueError('Invalid packed block-state length')
    packed=[_integer(v,'packed block state') for v in data]
    if any(v<-(1<<63) or v>=(1<<63) for v in packed):raise ValueError('Invalid packed long')
    # A before/after validation sees the same complete sections repeatedly.
    # Bind every palette entry and packed long; never trust region timestamps,
    # filenames or an old world-level result. Changed bits necessarily miss.
    key=hashlib.sha256(struct.pack('>II',len(canonical),len(packed))+b''.join(canonical)+
                       struct.pack('>'+str(len(packed))+'q',*packed)).digest()
    cached=_BLOCK_STATE_CACHE.get(key)
    if cached is not None:return cached
    result=hashlib.sha256();mask=(1<<bits)-1
    for pos in range(4096):
        index=((packed[pos//per_long]&((1<<64)-1))>>((pos%per_long)*bits))&mask
        if index>=len(canonical):raise ValueError('Block-state index outside palette')
        result.update(canonical[index])
    value=result.hexdigest()
    if len(_BLOCK_STATE_CACHE)>=_BLOCK_STATE_CACHE_LIMIT:_BLOCK_STATE_CACHE.clear()
    _BLOCK_STATE_CACHE[key]=value
    return value


def biome_digest(section):
    if 'biomes' not in section:
        return _json_digest(['missing'])
    states = section['biomes']
    if not isinstance(states, dict) or set(states) - {'palette', 'data'}:
        raise ValueError('Invalid biome palette compound')
    palette = states.get('palette')
    if (not isinstance(palette, list) or not 1 <= len(palette) <= 64
            or any(not isinstance(s, str) or not re.fullmatch(r'[a-z0-9_.-]+:[a-z0-9_./-]+', s) for s in palette)):
        raise ValueError('Invalid biome palette')
    encoded = [bytes.fromhex(_json_digest(s)) for s in palette]
    data = states.get('data')
    if len(palette) == 1 and (data is None or data == []):
        return hashlib.sha256(encoded[0] * 64).hexdigest()
    bits = max(1, (len(palette) - 1).bit_length())
    per_long = 64 // bits
    if not isinstance(data, list) or len(data) != (64 + per_long - 1) // per_long:
        raise ValueError('Invalid packed biome length')
    packed = [_integer(v, 'packed biome') for v in data]
    if any(v < -(1 << 63) or v >= (1 << 63) for v in packed):
        raise ValueError('Invalid packed biome long')
    digest = hashlib.sha256()
    for pos in range(64):
        index = ((packed[pos // per_long] & ((1 << 64) - 1)) >> ((pos % per_long) * bits)) & ((1 << bits) - 1)
        if index >= len(encoded):
            raise ValueError('Biome index outside palette')
        digest.update(encoded[index])
    return digest.hexdigest()


def chunk_metadata(chunk, *, open_sky=False, block_sections=None):
    sections = chunk['sections']
    biomes = {str(_integer(s['Y'], 'section Y')): biome_digest(s) for s in sections}
    durable = {k: v for k, v in chunk.items()
               if k not in ('sections', 'block_entities', 'LastUpdate', 'block_ticks', 'fluid_ticks')}
    ticks = {k: _canonical_nbt(chunk[k]) for k in ('block_ticks', 'fluid_ticks') if k in chunk}
    retained = [{k: v for k, v in section.items() if k not in ('block_states', 'biomes')}
                for section in sections]
    aliases = []
    light_on = chunk.get('isLightOn')
    full_sky = bytes([255]) * 2048
    if (open_sky and isinstance(light_on, NBTNumber) and light_on.kind == 1 and light_on.value == 1
            and any(s.get('SkyLight') == full_sky for s in sections)):
        air = block_state_digest({})
        states = block_sections if block_sections is not None else {
            str(_integer(s['Y'], 'section Y')): block_state_digest(s) for s in sections}
        highest_block = max((int(y) for y, value in states.items() if value != air), default=-129)
        for original, record in zip(sections, retained):
            y = _integer(original['Y'], 'section Y')
            if original.get('SkyLight') != full_sky or y <= highest_block:
                continue
            above = sorted((s for s in sections if _integer(s['Y'], 'section Y') > y and 'SkyLight' in s),
                           key=lambda s: _integer(s['Y'], 'section Y'))
            # 1.21.1 SkyLightSectionStorage#getLightValue reads the nearest upper
            # layer's bottom plane, or 15 above all stored layers. Restrict this
            # alias to fully open Overworld air; block light and other data stay strict.
            if above:
                inherited = above[0]['SkyLight']
                if not isinstance(inherited, bytes) or len(inherited) != 2048 or inherited[:128] != full_sky[:128]:
                    continue
            record.pop('SkyLight')
            aliases.append(str(y))
    durable['sections'] = retained
    last_update = _canonical_nbt(chunk['LastUpdate']) if 'LastUpdate' in chunk else ['missing']
    return {'biomes': biomes, 'last_update': last_update, 'scheduled_ticks': ticks,
            'durable': _json_digest(_canonical_nbt(durable)),
            'complete': _json_digest(_canonical_nbt(chunk)), 'redundant_skylight': sorted(aliases)}


def typed_worldgen(settings):
    settings = copy.deepcopy(settings)
    for dimension in settings.get('dimensions', {}).values():
        records = dimension.get('generator', {}).get('biome_source', {}).get('biomes')
        if not isinstance(records, list):
            continue
        seen = set(); unique = []
        for record in records:
            identity = _json_digest(_canonical_nbt(record))
            if identity not in seen:
                seen.add(identity); unique.append(record)
        records[:] = unique
    return settings


def level_metadata(root):
    data = root['Data']
    fields = {k: _canonical_nbt(typed_worldgen(v) if k == 'WorldGenSettings' else v)
              for k, v in data.items()}
    return {'complete': _json_digest(_canonical_nbt(root)), 'fields': fields,
            'root': _json_digest(_canonical_nbt({k: v for k, v in root.items() if k != 'Data'}))}


def _encoded_number(value, kind):
    if (not isinstance(value, list) or len(value) != 3 or value[:2] != ['number', kind]
            or not isinstance(value[2], list) or len(value[2]) != 2 or value[2][0] != 'integer'
            or type(value[2][1]) is not int):
        raise ValueError('Invalid typed level counter')
    return value[2][1]


def _known_load_schedules(events, clock):
    # Locked Structory Towers 1.0.17 and Dungeons and Taverns 4.4.4 invoke
    # these functions from minecraft:load, replacing their pending callbacks.
    # Exact names, callback types, shapes and delays are retained; unknown
    # schedules, event additions/removals and duplicate names remain strict.
    expected = copy.deepcopy(events)
    if not isinstance(expected, list) or expected[:3] != ['array', 9, 10] or len(expected) != 4:
        return events
    matches = set()
    delays = {'structory_towers:fix_pillager': 69, 'nova_structures:tick': 5}
    for event in expected[3]:
        if not isinstance(event, list) or len(event) != 2 or event[0] != 'compound':
            return events
        fields = dict(event[1])
        name = fields.get('Name')
        if isinstance(name, list) and len(name) == 2 and name[0] == 'string' and name[1] in delays:
            if name[1] in matches:
                return events
            callback = ['compound', [['Name', name],
                                     ['Type', ['string', 'minecraft:function']]]]
            if set(fields) != {'Callback', 'Name', 'TriggerTime'} or fields['Callback'] != callback:
                return events
            _encoded_number(fields['TriggerTime'], 4)
            matches.add(name[1])
            fields['TriggerTime'] = _canonical_nbt(NBTNumber(4, clock + delays[name[1]]))
            event[1] = [[key, value] for key, value in sorted(fields.items())]
    if matches:
        expected[3].sort(key=lambda event: _encoded_number(dict(event[1])['TriggerTime'], 4))
    return expected if matches else events


def compare_level(before, after):
    if before['root'] != after['root'] or before['fields'].keys() != after['fields'].keys():
        raise RuntimeError('World level root or metadata fields changed')
    old, new = before['fields'], after['fields']
    delta = 0
    if 'Time' in old:
        delta = _encoded_number(new['Time'], 4) - _encoded_number(old['Time'], 4)
        if not 0 <= delta <= 12000:
            raise RuntimeError('Unexplained world clock change during isolated boot')
    changed = []
    for key in old:
        if old[key] == new[key]:
            continue
        if key == 'Time':
            continue
        if key == 'DayTime':
            if _encoded_number(new[key], 4) - _encoded_number(old[key], 4) == delta:
                continue
        elif key == 'LastPlayed':
            if _encoded_number(new[key], 4) >= _encoded_number(old[key], 4):
                continue
        elif key in ('rainTime', 'thunderTime', 'clearWeatherTime'):
            if _encoded_number(new[key], 3) == max(0, _encoded_number(old[key], 3) - delta):
                continue
        elif key == 'ScheduledEvents' and 'Time' in old:
            if new[key] == _known_load_schedules(old[key], _encoded_number(old['Time'], 4)):
                continue
        changed.append(key)
    if changed:
        raise RuntimeError('Durable world level metadata changed: ' + _diagnostics('fields', changed))


def chunk_evidence(region,index,chunk):
    if not isinstance(chunk,dict):raise ValueError('Invalid chunk compound')
    match=re.fullmatch(r'r\.(-?\d+)\.(-?\d+)\.mca',Path(region).name)
    if not match or not 0<=index<1024:raise ValueError('Invalid chunk key')
    x,z=_integer(chunk.get('xPos'),'chunk xPos'),_integer(chunk.get('zPos'),'chunk zPos')
    if (x,z)!=(int(match[1])*32+index%32,int(match[2])*32+index//32):raise ValueError('Chunk coordinates do not match region slot')
    sections=chunk.get('sections')
    if not isinstance(sections,list):raise ValueError('Missing chunk sections')
    section_hashes={}
    for section in sections:
        if not isinstance(section,dict):raise ValueError('Invalid chunk section')
        y=str(_integer(section.get('Y'),'section Y'))
        if y in section_hashes:raise ValueError('Duplicate chunk section')
        section_hashes[y]=block_state_digest(section)
    entities=chunk.get('block_entities')
    if not isinstance(entities,list):raise ValueError('Missing chunk block_entities')
    entity_hashes={}
    for entity in entities:
        if not isinstance(entity,dict) or not isinstance(entity.get('id'),str) or not entity['id']:raise ValueError('Invalid block entity identity')
        ex,ey,ez=(_integer(entity.get(k),'block entity '+k) for k in ('x','y','z'))
        if ex//16!=x or ez//16!=z:raise ValueError('Block entity outside its chunk')
        key=f'{ex},{ey},{ez}'
        if key in entity_hashes:raise ValueError('Duplicate block entity position')
        entity_hashes[key]={'id':entity['id'],'sha256':_json_digest(_canonical_nbt(entity))}
    return section_hashes,entity_hashes


def _int_array(value, length, context):
    if not isinstance(value,list) or len(value)!=length or (isinstance(value,NBTList) and value.kind!=11):
        raise ValueError('Invalid '+context+' int array')
    result=[_integer(v,context) for v in value]
    if any(v<-(1<<31) or v>=(1<<31) for v in result):raise ValueError('Invalid '+context+' int range')
    return result


def entity_chunk_evidence(region,index,chunk):
    """Preserve every entity, passenger and complete inventory by UUID.

    Top-level Entities list order is storage order, not durable game state.
    Passenger order and every entity field remain strict, except attribute-map
    serialization order and whole-turn yaw aliases proven on the native copy. Unknown root fields are retained in the metadata hash as well.
    """
    if not isinstance(chunk,dict):raise ValueError('Invalid entity chunk compound')
    match=re.fullmatch(r'r\.(-?\d+)\.(-?\d+)\.mca',Path(region).name)
    if not match or not 0<=index<1024:raise ValueError('Invalid entity chunk key')
    position=_int_array(chunk.get('Position'),2,'entity chunk Position')
    expected=[int(match[1])*32+index%32,int(match[2])*32+index//32]
    if position!=expected:raise ValueError('Entity chunk Position does not match region slot')
    version=chunk.get('DataVersion')
    if _integer(version,'entity chunk DataVersion')<=0 or (isinstance(version,NBTNumber) and version.kind!=3):
        raise ValueError('Invalid entity chunk DataVersion')
    entities=chunk.get('Entities')
    if not isinstance(entities,list) or (isinstance(entities,NBTList) and (entities.kind!=9 or (entities and entities.element_kind!=10))):
        raise ValueError('Invalid entity chunk Entities list')
    records={}
    def visit(entity,parent=None):
        if not isinstance(entity,dict):raise ValueError('Invalid entity compound')
        name=entity.get('id')
        if not isinstance(name,str) or not re.fullmatch(r'[a-z0-9_.-]+:[a-z0-9_./-]+',name):raise ValueError('Invalid entity type')
        identity=_int_array(entity.get('UUID'),4,'entity UUID')
        key=''.join(f'{v&0xffffffff:08x}' for v in identity)
        if key in records:raise ValueError('Duplicate entity UUID: '+key)
        pos=entity.get('Pos')
        if not isinstance(pos,list) or len(pos)!=3 or (isinstance(pos,NBTList) and (pos.kind!=9 or pos.element_kind!=6)):
            raise ValueError('Invalid entity Pos list')
        for value in pos:
            if isinstance(value,NBTNumber) and value.kind!=6:raise ValueError('Invalid entity Pos number type')
            value=_plain(value)
            if type(value) not in (int,float) or not math.isfinite(value):raise ValueError('Invalid entity Pos number')
        records[key]={'id':name,'sha256':_json_digest(_canonical_nbt(_entity_content(entity))),'passenger_of':parent}
        if 'Passengers' in entity:
            passengers=entity['Passengers']
            if not isinstance(passengers,list) or (isinstance(passengers,NBTList) and (passengers.kind!=9 or (passengers and passengers.element_kind!=10))):
                raise ValueError('Invalid entity Passengers list')
            for passenger in passengers:visit(passenger,key)
    for entity in entities:visit(entity)
    metadata={key:value for key,value in chunk.items() if key!='Entities'}
    return {'metadata_sha256':_json_digest(_canonical_nbt(metadata)),'entities':records}


def _read_typed(path):
    with path.open('rb') as stream:
        magic=stream.read(2);stream.seek(0)
        reader=gzip.GzipFile(fileobj=stream) if magic==b'\x1f\x8b' else stream
        raw=reader.read(LIMIT+1)
    if len(raw)>LIMIT:raise ValueError('NBT file bound')
    return loads(raw,typed=True)


def _mfix_path(name):
    return bool(re.fullmatch(r'(?:(?:DIM-1|DIM1)/|dimensions/[a-z0-9_.-]+/[a-z0-9_./-]+/)?mfix_stronghold_cache_v2\.nbt',name))


def _sort_saved_map(rows, keys):
    if not isinstance(rows, NBTList) or rows.kind != 9 or rows.element_kind != 10:
        raise ValueError('Unknown saved map type')
    identities = []
    for row in rows:
        if not isinstance(row, dict) or any(not isinstance(row.get(k), str) for k in keys):
            raise ValueError('Unknown saved map identity')
        identities.append(tuple(row[k] for k in keys))
    if len(set(identities)) != len(identities):
        raise ValueError('Duplicate saved map identity')
    rows.sort(key=lambda row: tuple(row[k] for k in keys))


def _physical_waystones(region, chunk, anchors):
    parent = Path(region).parent.parent.as_posix()
    dimension = {'.': 'minecraft:overworld', 'DIM-1': 'minecraft:the_nether',
                 'DIM1': 'minecraft:the_end'}.get(parent)
    if parent.startswith('dimensions/'):
        parts = parent.split('/')
        dimension = parts[1] + ':' + '/'.join(parts[2:])
    if dimension is None:
        return
    for row in chunk.get('block_entities', []):
        if row.get('id') == 'waystones:waystone':
            uid = tuple(_int_array(row.get('UUID'), 4, 'waystone UUID'))
            pos = tuple(_integer(row.get(axis), 'waystone ' + axis) for axis in ('x', 'y', 'z'))
            anchors.setdefault((dimension, uid), []).append(pos)


def auxiliary_semantics(path,name,waystones=None):
    if path.parent.name=='poi' and path.suffix=='.mca':
        # Region allocation, timestamps and zero padding are not POI state.
        return {'kind':'poi','records':{str(i):_json_digest(_canonical_nbt(c))
                                     for i,c in _region_records(path,allow_empty=True)}}
    raid=bool(re.fullmatch(r'(?:(?:DIM-1|DIM1)/|dimensions/[a-z0-9_.-]+/[a-z0-9_./-]+/)?data/raids(?:_end)?\.dat',name))
    petroleum=name=='data/ImmersivePetroleum-ReservoirRegions.dat'
    colonies=name=='data/minecolonies_colony_manager.dat'
    scoreboard=name=='data/scoreboard.dat'
    waystone=name=='data/waystones.dat'
    if not (raid or petroleum or colonies or scoreboard or waystone or _mfix_path(name)):return None
    value=_read_typed(path)
    complete=_json_digest(_canonical_nbt(value))
    if _mfix_path(name):
        if any(not re.fullmatch('[a-f0-9]{64}',k) for k in value):raise ValueError('Unknown ModernFix cache schema')
        return {'kind':'mfix-cache','entries':{k:_json_digest(_canonical_nbt(v)) for k,v in value.items()}}
    data=value.get('data')
    if not isinstance(data,dict):raise ValueError('Unknown saved-data schema')
    if scoreboard:
        # Vanilla serializes maps in hash iteration order. Preserve all fields,
        # score values, numeric types and unknown data; sort only map entries.
        _sort_saved_map(data.get('Objectives'), ('Name',))
        _sort_saved_map(data.get('PlayerScores'), ('Name', 'Objective'))
    if waystone:
        rows=data.get('Waystones')
        if not isinstance(rows,NBTList) or rows.kind!=9 or rows.element_kind!=10:
            raise ValueError('Unknown Waystones saved-data schema')
        seen=set()
        for row in rows:
            uid=tuple(_int_array(row.get('WaystoneUid'),4,'waystone index UUID'))
            if uid in seen:raise ValueError('Duplicate Waystones index UUID')
            seen.add(uid)
            pos=tuple(_int_array(row.get('BlockPos'),3,'waystone index position'))
            physical=sorted((waystones or {}).get((row.get('World'),uid),[]))
            # Waystones 21.1.45 onLoad sets the index to worldPosition. Both
            # blocks of one tall waystone have the same UUID. Only that exact
            # adjacent vertical pair can alias; block contents remain checked.
            if (row.get('Type')=='waystones:waystone' and len(physical)==2
                    and physical[0][0]==physical[1][0] and physical[0][2]==physical[1][2]
                    and physical[1][1]==physical[0][1]+1 and pos in physical):
                row['BlockPos']=NBTList(physical[0],kind=11)
    if (raid and set(data)=={'NextAvailableID','Tick','Raids'} and isinstance(data['Raids'],list)
            and not data['Raids'] and isinstance(data['Tick'],NBTNumber) and data['Tick'].kind==3):
        # An empty raid has no wave/progress to advance. IDs and every other tag remain.
        data['Tick']=NBTNumber(3,0)
    if petroleum:
        regions=data.get('regions')
        if not isinstance(regions,list):raise ValueError('Unknown petroleum region map')
        keys=[]
        for region in regions:
            if not isinstance(region,dict):raise ValueError('Invalid petroleum region')
            keys.append((_integer(region.get('x'),'region x'),_integer(region.get('z'),'region z')))
        if len(set(keys))!=len(keys):raise ValueError('Duplicate petroleum region coordinates')
        regions.sort(key=lambda r:(_integer(r['x'],'region x'),_integer(r['z'],'region z')))
    if colonies:
        # CompatibilityManager writes Map.entrySet(), then reads by block Name.
        # Its duplicate-value filter makes ambiguous item mappings order-sensitive:
        # refuse them, rather than normalizing away a potentially different load.
        try:rows=data['minecolonies']['colonymanager']['compatabilityManager']['tagSapLeaves']
        except (KeyError,TypeError):raise ValueError('Unknown MineColonies compatibility schema')
        if not isinstance(rows,NBTList) or rows.element_kind!=10:
            raise ValueError('Unknown MineColonies leaf map type')
        names=[];items=[]
        for row in rows:
            if not isinstance(row,dict) or not isinstance(row.get('stack'),dict):
                raise ValueError('Invalid MineColonies leaf map entry')
            name,item=row.get('Name'),row['stack'].get('id')
            if not all(isinstance(s,str) and re.fullmatch(r'[a-z0-9_.-]+:[a-z0-9_./-]+',s) for s in (name,item)):
                raise ValueError('Invalid MineColonies leaf map identity')
            names.append(name);items.append(item)
        if len(set(names))!=len(names) or len(set(items))!=len(items):
            raise ValueError('Ambiguous MineColonies leaf map')
        rows.sort(key=lambda row:row['Name'])
    result={'kind':'nbt','sha256':_json_digest(_canonical_nbt(value))}
    if scoreboard or waystone:
        result['complete']=complete  # Bind exact saved state in stopped checkpoints.
    return result


def auxiliary_files(world,waystones=None):
    """Preserve all other durable world data, including unknown mods.

    POI records and the exact observed vanilla/ImmersivePetroleum/MineColonies/ModernFix
    files use complete typed NBT evidence with narrowly documented aliases.
    FTB data, quests, stats, advancements and unknown mod files remain strict
    bytes. No directory of mod data is exempted; files cannot disappear.
    """
    world=Path(world)
    result={}
    for path in sorted(world.rglob('*')):
        mode=path.lstat().st_mode
        if stat.S_ISDIR(mode):continue
        if not stat.S_ISREG(mode):raise ValueError('Non-regular world preservation file: '+path.relative_to(world).as_posix())
        name=path.relative_to(world).as_posix()
        if name in ('level.dat','level.dat_old','session.lock'):continue
        if path.parent.name in ('region','entities') and path.suffix=='.mca':continue
        semantic=auxiliary_semantics(path,name,waystones)
        result[name]=semantic if semantic is not None else {'size':path.stat().st_size,'sha256':digest(path)}
    return result


def _same_auxiliary(name,before,after):
    if before==after:return True
    if name in ('data/scoreboard.dat','data/waystones.dat'):
        return (isinstance(before,dict) and isinstance(after,dict)
                and set(before)==set(after)=={'kind','sha256','complete'}
                and before['kind']==after['kind']=='nbt' and before['sha256']==after['sha256'])
    if (not _mfix_path(name) or not isinstance(before,dict) or not isinstance(after,dict)
            or before.get('kind')!='mfix-cache' or after.get('kind')!='mfix-cache'):
        return False
    old,new=before['entries'],after['entries']
    # Retain every existing key and its complete positions. Only additional keys
    # which alias an already stored identical list are harmless cache warming.
    return (all(new.get(k)==v for k,v in old.items())
            and all(k in old or v in old.values() for k,v in new.items()))


def fingerprint(world):
    world=Path(world)
    # The disposable server writes this tree as UID1000. Never follow links
    # it introduced when the administrator subsequently reads preservation data.
    if world.is_symlink() or any(p.is_symlink() for p in world.rglob('*')):
        raise ValueError('Symlink in world preservation data')
    # Reject pipes/devices before level/player/region readers could open them.
    for path in world.rglob('*'):
        mode=path.lstat().st_mode
        if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise ValueError('Non-regular world preservation file: '+path.relative_to(world).as_posix())
    level=read(world/'level.dat')['Data']
    level_proof=level_metadata(read(world/'level.dat',typed=True))
    if not isinstance(level,dict) or not isinstance(level.get('LevelName'),str) or not isinstance(level.get('WorldGenSettings'),dict):
        raise ValueError('Missing world identity or generation settings')
    players={p.name:digest(p) for p in sorted((world/'playerdata').glob('*.dat'))}
    section_hashes={};entity_hashes={};metadata={};waystones={}
    for region,index,chunk in chunks(world):
        key=region+':'+str(index)
        if key in section_hashes:raise ValueError('Duplicate chunk key')
        try:
            section_hashes[key],entity_hashes[key]=chunk_evidence(region,index,chunk)
            metadata[key]=chunk_metadata(chunk,open_sky=Path(region).parent.as_posix()=='region',
                                         block_sections=section_hashes[key])
            _physical_waystones(region,chunk,waystones)
        except (ValueError,TypeError) as error:
            raise ValueError(key+': '+str(error)) from error
    entity_chunks={};seen=set()
    for region,index,chunk in chunks(world,'entities'):
        key=region+':'+str(index)
        if key in entity_chunks:raise ValueError('Duplicate entity chunk key')
        try:
            record=entity_chunk_evidence(region,index,chunk)
            dimension=Path(region).parent.parent.as_posix()
            for identity in record['entities']:
                if (dimension,identity) in seen:raise ValueError('Duplicate entity UUID across chunks: '+identity)
                seen.add((dimension,identity))
            entity_chunks[key]=record
        except (ValueError,TypeError) as error:
            raise ValueError(key+': '+str(error)) from error
    files=auxiliary_files(world,waystones)
    worldgen,duplicates=canonical_worldgen(level.get('WorldGenSettings'))
    return {'format':FINGERPRINT_FORMAT,'level_name':level.get('LevelName'),'worldgen':worldgen,
            'duplicate_biome_entries':duplicates,'players':players,'chunks':sorted(section_hashes),
            'sections':section_hashes,'block_entities':entity_hashes,
            'level_metadata':level_proof,'chunk_metadata':metadata,
            'entity_chunks':entity_chunks,'auxiliary_files':files}


def canonical_worldgen(settings):
    """Normalize only exact duplicate climate->same-biome records.

    Observed on an unchanged 1.21.1 world: Quark appends its identical
    glimmering_weald record on load (six copies became seven). This is not a
    weighted list; identical nearest-climate parameters select the same biome.
    New/removed UNIQUE rules, seeds and all other generator data remain strict.
    """
    settings=copy.deepcopy(settings)
    duplicates={}
    for name,dimension in (settings or {}).get('dimensions',{}).items():
        source=dimension.get('generator',{}).get('biome_source',{})
        records=source.get('biomes')
        if not isinstance(records,list):continue
        encoded=[json.dumps(r,sort_keys=True,separators=(',',':')) for r in records]
        # Preserve the order of distinct rules; ties between different biomes
        # must not be hidden as an innocuous reorder.
        unique=list(dict.fromkeys(encoded))
        source['biomes']=[json.loads(r) for r in unique]
        duplicates[name]=len(encoded)-len(unique)
    return settings,duplicates


def preservation_digest(evidence):
    """Stable checkpoint identity for a FINAL STOPPED live-world comparison.

    Only semantic evidence is hashed; observed duplicate climate-rule counts
    are informational. Chunk additions affect this digest even though isolated
    boot comparison permits wholly new generated chunks.
    """
    if evidence.get('format')!=FINGERPRINT_FORMAT:raise ValueError('Obsolete world preservation evidence')
    required=('format','level_name','worldgen','players','chunks','sections','block_entities','entity_chunks','auxiliary_files','level_metadata','chunk_metadata')
    values={key:evidence[key] for key in required}
    if any(set(values['chunks'])!=set(values[key]) for key in ('sections','block_entities','chunk_metadata')):raise ValueError('Incomplete chunk preservation evidence')
    if len(values['chunks'])!=len(set(values['chunks'])):raise ValueError('Duplicate chunk preservation evidence')
    values['chunks']=sorted(values['chunks'])
    return _json_digest(values)


def _diagnostics(label,values):
    values=sorted(values)
    return label+'='+json.dumps(values[:32],separators=(',',':'))+(f' (+{len(values)-32} more)' if len(values)>32 else '')


def _advance_scheduled_ticks(ticks, delta):
    expected=copy.deepcopy(ticks)
    for rows in expected.values():
        if (not isinstance(rows,list) or len(rows)!=4 or rows[:2]!=['array',9]
                or rows[2] not in (0,10) or (rows[2]==0 and rows[3])):
            return ticks
        for row in rows[3]:
            if not isinstance(row,list) or len(row)!=2 or row[0]!='compound':
                return ticks
            fields=dict(row[1])
            try: delay=_encoded_number(fields['t'],3)
            except (KeyError,ValueError):return ticks
            # Never excuse an executed/dropped tick or a clock/type change.
            if delay < delta:return ticks
            fields['t']=_canonical_nbt(NBTNumber(3,delay-delta))
            row[1]=[[key,value] for key,value in sorted(fields.items())]
    return expected


def compare(before,after):
    preservation_digest(before);preservation_digest(after)
    if before['level_name']!=after['level_name'] or before['worldgen']!=after['worldgen']:
        raise RuntimeError('World identity or generation settings changed')
    compare_level(before['level_metadata'],after['level_metadata'])
    if before['players']!=after['players']:
        changed={k for k in before['players'].keys()|after['players'].keys() if before['players'].get(k)!=after['players'].get(k)}
        raise RuntimeError('Existing character files changed without players in validation: '+_diagnostics('players',changed))
    changed_files={key for key in before['auxiliary_files'].keys()|after['auxiliary_files'].keys()
                   if not _same_auxiliary(key,before['auxiliary_files'].get(key),after['auxiliary_files'].get(key))}
    changed_entity_chunks=[];changed_mobile_entities=[]
    for key in before['entity_chunks'].keys()|after['entity_chunks'].keys():
        be,ae=before['entity_chunks'].get(key),after['entity_chunks'].get(key)
        if be==ae:continue
        changed_entity_chunks.append(key)
        old_entities=be['entities'] if be else {};new_entities=ae['entities'] if ae else {}
        changed_mobile_entities.extend(key+'@'+identity for identity in old_entities.keys()|new_entities.keys()
                                       if old_entities.get(identity)!=new_entities.get(identity))
    if changed_files or changed_entity_chunks:
        raise RuntimeError('World progress or entities changed: '+_diagnostics('files',changed_files)+'; '+
                           _diagnostics('entity_chunks',changed_entity_chunks)+'; '+_diagnostics('entities',changed_mobile_entities))
    old,new=set(before['chunks']),set(after['chunks'])
    if old-new:raise RuntimeError('Existing chunks disappeared: '+_diagnostics('chunks',old-new))
    changed_sections=[];changed_entities=[];changed_metadata=[]
    for chunk in sorted(old):
        bm,am=before['chunk_metadata'][chunk],after['chunk_metadata'][chunk]
        valid_update = bm['last_update'] == am['last_update']
        if not valid_update:
            try:
                previous_update = _encoded_number(bm['last_update'], 4)
                next_update = _encoded_number(am['last_update'], 4)
                previous_clock = _encoded_number(before['level_metadata']['fields']['Time'], 4)
                next_clock = _encoded_number(after['level_metadata']['fields']['Time'], 4)
                valid_update = 0 <= previous_update <= previous_clock <= next_update == next_clock
            except (ValueError, KeyError):
                valid_update = False
        ticks_equal = bm['scheduled_ticks'] == am['scheduled_ticks']
        if not ticks_equal and valid_update:
            previous_clock = _encoded_number(before['level_metadata']['fields']['Time'],4)
            next_clock = _encoded_number(after['level_metadata']['fields']['Time'],4)
            if (am['last_update']==_canonical_nbt(NBTNumber(4,next_clock))
                    and 0 <= next_clock-previous_clock <= 12000):
                ticks_equal = am['scheduled_ticks'] == _advance_scheduled_ticks(
                    bm['scheduled_ticks'],next_clock-previous_clock)
        if bm['biomes']!=am['biomes'] or bm['durable']!=am['durable'] or not valid_update or not ticks_equal:
            changed_metadata.append(chunk)
        bs,as_=before['sections'][chunk],after['sections'][chunk]
        # Additional sections/entities in an existing chunk are unexplained
        # modifications, not a wholly new chunk generated at the loaded edge.
        changed_sections.extend(chunk+'@'+y for y in bs.keys()|as_.keys() if bs.get(y)!=as_.get(y))
        be,ae=before['block_entities'][chunk],after['block_entities'][chunk]
        changed_entities.extend(chunk+'@'+key for key in be.keys()|ae.keys() if be.get(key)!=ae.get(key))
    if changed_sections or changed_entities:
        raise RuntimeError('Existing world contents changed: '+_diagnostics('sections',changed_sections)+'; '+_diagnostics('block_entities',changed_entities))
    if changed_metadata:
        raise RuntimeError('Existing chunk metadata changed: '+_diagnostics('chunks',changed_metadata))
    return {'player_files_unchanged':len(before['players']), 'existing_chunks_retained':len(old),
            'existing_sections_unchanged':sum(map(len,before['sections'].values())),
            'existing_block_entities_retained':sum(map(len,before['block_entities'].values())),
            'existing_block_entity_contents_unchanged':True,'existing_block_states_unchanged':True,
            'world_identity_unchanged':True,'durable_level_metadata_unchanged':True,
            'existing_chunk_metadata_unchanged':True,'existing_biomes_unchanged':True,
            'redundant_skylight_before':sum(len(v['redundant_skylight']) for v in before['chunk_metadata'].values()),
            'redundant_skylight_after':sum(len(v['redundant_skylight']) for v in after['chunk_metadata'].values()),
            'entity_chunks_unchanged':len(before['entity_chunks']),
            'existing_entities_unchanged':sum(len(chunk['entities']) for chunk in before['entity_chunks'].values()),
            'entity_contents_unchanged':True,'auxiliary_files_unchanged':len(before['auxiliary_files']),
            'redundant_cache_aliases_added':{name:len(after['auxiliary_files'][name]['entries'])-len(record['entries'])
                for name,record in before['auxiliary_files'].items()
                if record.get('kind')=='mfix-cache' and record!=after['auxiliary_files'].get(name)},
            # Starting the isolated server can generate wholly new edge chunks.
            # Report these explicitly; they never replace any prior chunk proof.
            'generated_chunks_added':sorted(new-old),
            'duplicate_biome_entries_before':before.get('duplicate_biome_entries',{}),
            'duplicate_biome_entries_after':after.get('duplicate_biome_entries',{})}
