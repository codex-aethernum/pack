"""Preserve live family progress across native load/save serialization."""
import copy
from pathlib import Path
import unittest
from unittest.mock import patch
import nbt


class LiveSavedDataTests(unittest.TestCase):
    def evidence(self, value, name, anchors=None):
        with patch.object(nbt, '_read_typed', return_value=copy.deepcopy(value)):
            return nbt.auxiliary_semantics(Path('/unused') / name, name, anchors or {})

    def test_scoreboard_map_order_preserves_every_score_and_objective(self):
        name = 'data/scoreboard.dat'
        v = {'DataVersion': nbt.NBTNumber(3, 3955), 'data': {
            'Objectives': nbt.NBTList([{'Name': 'aeth_auto', 'CriteriaName': 'dummy'},
                {'Name': 'aeth_deaths', 'CriteriaName': 'deathCount'}], element_kind=10),
            'PlayerScores': nbt.NBTList([{'Name': 'Son', 'Objective': 'aeth_auto', 'Score': nbt.NBTNumber(3, 1)},
                {'Name': '#serial', 'Objective': 'aeth_deaths', 'Score': nbt.NBTNumber(3, 6)}], element_kind=10),
            'Teams': nbt.NBTList([], element_kind=10)}}
        before = self.evidence(v, name)
        v['data']['Objectives'].reverse(); v['data']['PlayerScores'].reverse()
        after = self.evidence(v, name)
        self.assertTrue(nbt._same_auxiliary(name, before, after))
        self.assertNotEqual(before, after)  # Final stopped checkpoint still changes.
        for field in ('Score', 'Name', 'Objective', 'unknown'):
            changed = copy.deepcopy(v)
            changed['data']['PlayerScores'][0][field] = nbt.NBTNumber(3, 99) if field == 'Score' else 'changed'
            self.assertFalse(nbt._same_auxiliary(name, before, self.evidence(changed, name)))
        for change in ('delete-score', 'delete-objective', 'objective-data', 'score-type', 'root-data'):
            changed = copy.deepcopy(v)
            if change == 'delete-score': changed['data']['PlayerScores'].pop()
            elif change == 'delete-objective': changed['data']['Objectives'].pop()
            elif change == 'objective-data': changed['data']['Objectives'][0]['CriteriaName'] = 'dummy'
            elif change == 'score-type': changed['data']['PlayerScores'][0]['Score'] = nbt.NBTNumber(4, 6)
            else: changed['unknown'] = 'must remain'
            with self.subTest(change=change):
                self.assertFalse(nbt._same_auxiliary(name, before, self.evidence(changed, name)))
        v['data']['PlayerScores'].append(copy.deepcopy(v['data']['PlayerScores'][0]))
        with self.assertRaises(ValueError): self.evidence(v, name)

    def test_only_two_halves_of_same_physical_waystone_are_aliases(self):
        name = 'data/waystones.dat'; uid = (1, 2, 3, 4)
        anchors = {('minecraft:overworld', uid): [(-1, 93, 21), (-1, 94, 21)]}
        row = {'Type': 'waystones:waystone', 'WaystoneUid': nbt.NBTList(uid, kind=11),
            'World': 'minecraft:overworld', 'BlockPos': nbt.NBTList((-1, 94, 21), kind=11),
            'OwnerUsername': 'Son', 'NameV2': '"Home"', 'unknown': nbt.NBTNumber(1, 3)}
        v = {'data': {'Waystones': nbt.NBTList([row], element_kind=10)}}
        before = self.evidence(v, name, anchors)
        row['BlockPos'] = nbt.NBTList((-1, 93, 21), kind=11)
        after = self.evidence(v, name, anchors)
        self.assertTrue(nbt._same_auxiliary(name, before, after))
        self.assertNotEqual(before, after)
        for field, value in [('BlockPos', nbt.NBTList((-1, 92, 21), kind=11)),
                             ('World', 'minecraft:the_nether'), ('OwnerUsername', 'Other'),
                             ('unknown', nbt.NBTNumber(1, 4)), ('NameV2', '"Elsewhere"')]:
            bad = copy.deepcopy(v); bad['data']['Waystones'][0][field] = value
            self.assertFalse(nbt._same_auxiliary(name, before, self.evidence(bad, name, anchors)))
        unanchored = copy.deepcopy(v)
        unanchored['data']['Waystones'][0]['BlockPos'] = nbt.NBTList((-1, 94, 21), kind=11)
        self.assertFalse(nbt._same_auxiliary(name, after, self.evidence(unanchored, name, {})))
        ambiguous = {('minecraft:overworld', uid): [(-1, 93, 21), (-1, 95, 21)]}
        self.assertFalse(nbt._same_auxiliary(name, after, self.evidence(unanchored, name, ambiguous)))
        v['data']['Waystones'].clear()
        self.assertFalse(nbt._same_auxiliary(name, before, self.evidence(v, name, anchors)))

    def test_physical_waystone_evidence_keeps_dimension_uuid_and_both_positions(self):
        def block(y): return {'id': 'waystones:waystone', 'UUID': nbt.NBTList((1,2,3,4),kind=11),
                             'x': nbt.NBTNumber(3,-1), 'y': nbt.NBTNumber(3,y), 'z': nbt.NBTNumber(3,21)}
        anchors = {}
        nbt._physical_waystones('region/r.-1.0.mca', {'block_entities': [block(93),block(94)]}, anchors)
        self.assertEqual(anchors, {('minecraft:overworld',(1,2,3,4)): [(-1,93,21),(-1,94,21)]})
        nbt._physical_waystones('dimensions/mod/cave/region/r.-1.0.mca', {'block_entities': [block(30)]}, anchors)
        self.assertEqual(anchors[('mod:cave',(1,2,3,4))], [(-1,30,21)])

    def test_locked_load_callbacks_only_reschedule_their_exact_events(self):
        def event(name, t): return {'Name': name, 'Callback': {'Name': name, 'Type': 'minecraft:function'},
                                    'TriggerTime': nbt.NBTNumber(4, t)}
        events = nbt.NBTList([event('nova_structures:tick', 1004),
                             event('structory_towers:fix_pillager', 1054)], element_kind=10)
        root = {'Data': {'Time': nbt.NBTNumber(4, 1000), 'ScheduledEvents': events}}
        before = nbt.level_metadata(root)
        events[0]['TriggerTime'].value = 1005; events[1]['TriggerTime'].value = 1069
        root['Data']['Time'].value = 1001
        nbt.compare_level(before, nbt.level_metadata(root))
        for change in ('wrong-time', 'wrong-callback', 'remove', 'extra'):
            bad = copy.deepcopy(root)
            rows = bad['Data']['ScheduledEvents']
            if change == 'wrong-time': rows[0]['TriggerTime'].value += 1
            elif change == 'wrong-callback': rows[0]['Callback']['Type'] = 'other:function'
            elif change == 'remove': rows.pop()
            else: rows.append(event('custom:progress', 1005))
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                nbt.compare_level(before, nbt.level_metadata(bad))


if __name__ == '__main__': unittest.main()
