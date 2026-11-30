"""A timestamp or a later event identifier cannot resolve competing evidence."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'app'))
from admission_fixture import admit_note
from admission import review
from memory_runtime import MemoryRuntime,markdown,parse_note
from memory_integration import dispatch


class TemporalAnswers(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root=Path(temporary.name)
        self.vault=root/'vault'
        self.vault.mkdir()
        self.memory=MemoryRuntime(self.vault,root/'state.sqlite',use_models=False)
        self.addCleanup(self.memory.close)
        self.scope='D:/billing'
        self.now=datetime.now(timezone.utc)
        self.old=(self.now-timedelta(days=3)).isoformat()
        self.between=(self.now-timedelta(days=2)).isoformat()
        self.new=(self.now-timedelta(days=1)).isoformat()

    def fact(self,event,value,when,scope=None,subject='refund',kind='preference',quote=None,**extra):
        quote=quote or f'The recorded {subject} rule is {value}.'
        claims=[dict(subject=subject,predicate='rule',value=value,quote=quote,source='user',
                     scope=scope or self.scope,kind=kind,authority=True,verified_at=when,**extra)]
        retained=self.memory.retain(event,claims,{'user':quote},when)
        path=Path(retained['source'])
        admit_note(self.memory,path)
        return parse_note(path,self.vault)['permalink'],quote

    def ask(self,query='refund',**options):
        return dispatch(self.memory,'memory_reflect',dict(query=query,scope=self.scope,**options))['structuredContent']['result']

    def test_as_of_and_history_return_exact_scoped_observations(self):
        old=self.fact('old','one credit',self.old)
        new=self.fact('new','two credits',self.new)
        self.fact('foreign','foreign adjustment',self.old,scope='D:/other')
        answer=self.ask(as_of=self.between)
        self.assertEqual(answer['citations'],[old[0]])
        self.assertEqual(answer['support'],[{'citation':old[0],'quote':old[1]}])
        self.assertNotIn('two credits',str(answer))
        history=self.ask(history=True)
        self.assertEqual(history['status'],'historical_evidence')
        self.assertEqual([(r['occurred_at'],r['value']) for r in history['timeline']],
                         [(self.old,'one credit'),(self.new,'two credits')])
        self.assertEqual(history['citations'],[old[0],new[0]])
        self.assertEqual([r['state'] for r in history['timeline']],['superseded','current'])

    def test_equal_time_preferences_abstain_with_both_quotes(self):
        left=self.fact('a','one credit',self.old)
        right=self.fact('z','two credits',self.old)
        answer=self.ask()
        self.assertEqual(answer['status'],'conflicting_evidence')
        self.assertEqual({(s['citation'],s['quote']) for s in answer['support']},{left,right})
        self.assertEqual(self.memory.recall('refund',scope=self.scope,mode='text')['results'],[])

    def test_history_search_finds_a_replaced_value_and_its_original_wording(self):
        old=self.fact('old','ORBIT',self.old,quote='Use ORBIT for the Solstice account.')
        new=self.fact('new','NOVA',self.new)
        for query in ('ORBIT','Solstice'):
            with self.subTest(query=query):
                history=self.ask(query,history=True)
                self.assertEqual(history['citations'],[old[0],new[0]])
                self.assertEqual(history['timeline'][0]['quote'],old[1])

    def test_searching_one_side_of_a_conflict_preserves_both_sources(self):
        left=self.fact('left','ORBIT',self.old)
        right=self.fact('right','NOVA',self.old)
        answer=self.ask('ORBIT')
        self.assertEqual(answer['status'],'conflicting_evidence')
        self.assertEqual({(s['citation'],s['quote']) for s in answer['support']},{left,right})

    def test_missing_history_cannot_be_answered_from_a_later_fact(self):
        self.fact('new','two credits',self.new)
        result=self.ask(as_of=self.old)
        self.assertEqual(result['status'],'insufficient_evidence')
        self.assertEqual(result['citations'],[])

    def test_a_future_preference_does_not_replace_todays_rule(self):
        old=self.fact('old','one credit',self.old)
        self.fact('future','future credit',(self.now+timedelta(days=3)).isoformat())
        self.assertEqual(self.ask()['citations'],[old[0]])

    def test_history_cannot_recover_claims_outside_reviewed_spans(self):
        source,quote=self.fact('private','undisclosed amount',self.old)
        path=self.memory._event_path('private')
        note=parse_note(path,self.vault)
        review(self.memory.db,note,'accepted',self.scope,'Only this span was reviewed',
               {'current_spans':['recorded refund rule'],'effective_metadata':{'type':'preference','status':'accepted'}})
        self.assertEqual(self.ask(history=True)['citations'],[])
        self.assertEqual(self.memory.recall('refund',scope=self.scope,mode='text')['results'],[])

    def test_historical_fact_stops_at_explicit_expiry(self):
        ident,quote=self.fact('old','one credit',self.old,kind='fact',valid_until=self.new)
        self.assertEqual(self.ask(as_of=self.between)['citations'],[ident])
        self.assertEqual(self.ask(as_of=self.now.isoformat())['status'],'insufficient_evidence')

    def document(self,name,value,when,replaces=None):
        path=self.vault/(name+'.md')
        quote='Refund rule: '+value+'.'
        meta={'title':name,'permalink':'main/'+name,'scope':self.scope,'date':when,'fact_key':'refund',
              'value':value,'subject':'refund','predicate':'policy','type':'decision','status':'accepted'}
        if replaces:meta['supersedes']=[replaces]
        path.write_text(markdown(meta,quote),encoding='utf-8')
        admit_note(self.memory,path)
        return meta['permalink'],quote

    def test_superseding_document_applies_only_from_its_recorded_time(self):
        old=self.document('old-rule','one credit',self.old)
        new=self.document('new-rule','two credits',self.new,replaces=old[0])
        past=self.ask(as_of=self.between)
        self.assertEqual(past['citations'],[old[0]])
        self.assertEqual(past['support'][0]['quote'],old[1])
        self.assertEqual(self.ask(as_of=self.now.isoformat())['citations'],[new[0]])

    def test_conflicting_reviewed_documents_return_evidence_without_choosing_latest(self):
        left=self.document('left','one credit',self.old)
        right=self.document('right','two credits',self.new)
        answer=self.ask()
        self.assertEqual(answer['status'],'conflicting_evidence')
        self.assertEqual({(r['citation'],r['quote']) for r in answer['support']},{left,right})

    def test_future_reviewed_replacement_takes_effect_in_an_already_warm_reader(self):
        from unittest.mock import patch
        old=self.document('past','one credit',self.old)
        scheduled=self.now+timedelta(days=1)
        new=self.document('scheduled','two credits',scheduled.isoformat(),replaces=old[0])
        def result_at(moment):
            class Clock(datetime):
                @classmethod
                def now(cls,tz=None):return moment
            with patch('knowledge_lifecycle.datetime',Clock),patch('note_catalog.utcnow',return_value=moment):
                return [r['permalink'] for r in self.memory.recall('refund',scope=self.scope,mode='text')['results']]
        self.assertEqual(result_at(self.now),[old[0]])
        self.assertEqual(result_at(scheduled+timedelta(seconds=1)),[new[0]])

    def test_date_only_sources_do_not_acquire_an_invented_hour(self):
        ident,quote=self.document('dated','one credit',self.old[:10])
        self.assertEqual(self.ask(as_of=self.old[:10]+'T10:00:00+00:00')['citations'],[])
        answer=self.ask(history=True,as_of=self.old[:10])
        entry=answer['timeline'][0]
        self.assertEqual(entry['source'],ident)
        self.assertIsNone(entry['occurred_at'])
        self.assertEqual(entry['source_date'],self.old[:10])

    def test_observation_with_only_a_date_cannot_win_a_same_day_tie(self):
        day=self.old[:10]
        first=self.fact('uncertain','one credit',day)
        second=self.fact('precise','two credits',day+'T10:00:00+00:00')
        answer=self.ask()
        self.assertEqual(answer['status'],'conflicting_evidence')
        self.assertEqual(set(answer['citations']),{first[0],second[0]})
        history=self.ask(history=True,as_of=day)
        row=next(r for r in history['timeline'] if r['source']==first[0])
        self.assertEqual(row['source_date'],day)
        self.assertIsNone(row['occurred_at'])

    def test_ambiguous_timezone_cannot_supply_a_historical_instant(self):
        self.fact('naive','one credit',self.old[:19])
        self.assertEqual(self.ask(as_of=self.between)['status'],'insufficient_evidence')
