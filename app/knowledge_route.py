"""Cheap task routing over eligible projections. Labels rank claims; they never admit them."""
from dataclasses import dataclass
from functools import cached_property
from pathlib import PurePosixPath
import re
import unicodedata

from admission import canonical_scope


ACTIONS = {
    "research": ("借鉴","适配过","已适配","已采用","技术来源","开源","技术选型","参考实现","已有实现",
                 "上游项目","竞品","技术调研","参考项目","移植","prior art","open source","adopted","upstream"),
    "debug": ("故障","报错","排查","异常","失败","崩溃","错误","修复","定位问题","debug","error","traceback","failed"),
    "resume": ("交接","恢复会话","续接","压缩后","检查点","handoff","checkpoint","resume"),
    "verify": ("验收","测试","回归","对照实验","验证结果","benchmark","pytest","test suite"),
    "plan": ("设计方案","制定方案","架构设计","技术方案","规划设计","design plan"),
    "code": ("开发","实现功能","编码","写代码","新增功能","开始实现","改代码","重构","编程","改动代码",
             "写一个函数","写一个脚本","实现代码",
             "改一下代码","添加功能","implement","refactor","code change","coding","edit file"),
}
PRIOR = ("已借鉴","已经借鉴","借鉴过","已移植","已适配","已采用","已引入","已接入","已复用",
         "引入了","借鉴了","源自","参考了","adapted from","adopted","ported from","based on")
MUST = ("必须","禁止","务必","不得","严禁","须保持","不允许","must ","never ","required ")
NEGATIVE_ADOPTION=re.compile(r"(?:未曾?|没有|没|不曾?|尚未|从未|并非|并未)\s*(?:实际|真正)?"
                             r"(?:借鉴|采用|引入|移植|适配|复用|接入)|(?:not|never)\s+(?:adopted|adapted|used|ported)")
DOMAINS = (
    ("记忆","知识库","上下文","memory","context engine"),
    ("机械","机器人","控制器","运动仿真","robotics"),
    ("前端","网页","界面","frontend","样式"),
    ("计费","费用","运价","价格","财务"),
    ("推荐系统","推荐算法","协同过滤","粗排","双塔"),
    ("视频","分镜","剪辑","字幕"),
    ("数据库","sql","存储引擎","事务隔离"),
)


def domains(value):
    return {i for i,group in enumerate(DOMAINS) if any(t in value for t in group)}


def distinctive(words):
    return {w for w in words if w and w[0] not in "的了着在和与是我很为" and w[-1] not in "的了与和是为我"}
COMMON = {"project","项目","功能","已有","怎么","请问","我们","希望","需要","使用","实现","建议","系统",
          "请帮","工作","当前","要求","处理","情况","记录","哪些","执行","任务","帮我","这个","一下","问题",
          "时候","可以","进行","有哪","相关","现在","新的","按照","确认","知识","进行","然后","之前",
          "了解","其他","代码","有什么","值得","还有","关于","步骤","开源","曾经","调研","了哪",
          "参考","检索","开始","资料","重要","方案","设计","运行","默认","下一","一个","选择","进行","工具",
          "what","how","can","is","it","to","a","in","this","you","for","on","of","please","with","the","we","do"}


# Remove request scaffolding before inferring that the user has left a topic
# unspecified. "Other open source projects?" can use a project's adoption log.
# A named subject outside that log needs its own supporting match.
GENERAL_RESEARCH=re.compile(
    r"值得(?:我们)?借鉴|请排除|之前引入|我们|工程|项目|技术|系统|框架|方案|开源|候选|参考|调研|"
    r"实现|借鉴|引入|值得|类似于|类似|哪些|还有|可以|以前|是否|已有|其他|或者|如何|已经|选型|"
    r"\b(?:any|other|open|source|projects?|implementations?|alternatives?|prior|art|to|consider)\b")
WEAK={"恢复","失败","错误","故障","重试","原因","复用","借鉴","问题","使用","出现","例外",
      "需要","结果","应用","保留","支持","系统","成功","默认","应该","其他","不能","处理",
      "实际","继续","明确","重新","完整","用户","来源","所有","两个","自动","直接","说明",
      "而且","最新","整体","目标","具体","当前","代表","一步","影响","分支","完成","还会"}
COMMON_NAMES={"skill","skills","todo","main","bridge","context","rail","hook","required","github"}
GLOBAL_SUBJECTS={"大厂","云端","交接"}
RELATED=("相关经验","类似案例","同类","相关资料","other examples","similar cases")
ARCHIVES=("解压","压缩包","压缩文件","文件压缩","压缩成","归档文件",".zip",".7z",".rar","unzip","untar")


def archive_overlap(question, source, matched):
    """Shared bigrams in file compression and chat compaction do not establish relevance."""
    if not any(term in question for term in ARCHIVES):
        return False
    if any(term in source for term in ARCHIVES) or any(t in question for t in ("会话","上下文","聊天","对话")):
        return False
    # Remove the ambiguous phrases before tokenization so boundary bigrams
    # cannot count as independent evidence. Preserve error codes and subjects.
    from memory_runtime import tokens
    for word in ("解压缩","解压","文件","压缩"):
        question=question.replace(word," ")
    return not (matched.intersection(tokens(question))-WEAK-COMMON_NAMES)


def subject(question,workspace):
    return GENERAL_RESEARCH.sub(" ",question.replace(workspace," ") if workspace else question)


_EXPLICIT_RE = re.compile(r'\b(?:AND|OR|NOT)\b|"[^"]+"')
_SUBJECT_RE = re.compile(r"[\u3400-\u9fff]{2,}|[a-z0-9_]{3,}")


class ReviewMatcher:
    """Cache only query matches. Admission and exact excerpts remain note-local."""
    def __init__(self, question):
        self.question = question
        self.positions = {}
        self.matches = {}

    def locations(self, term):
        if term not in self.positions:
            word = unicodedata.normalize("NFKC", term).casefold()
            spans = ()
            if word in self.question:
                pattern = re.escape(word)
                if word.isascii():
                    pattern = r"(?<![a-z0-9_])" + pattern + r"(?![a-z0-9_])"
                spans = tuple(hit.span() for hit in re.compile(pattern).finditer(self.question))
            self.positions[term] = spans
        return self.positions[term]

    def accepts(self, facets, *, max_terms=16):
        groups = tuple(tuple(t for t in group[:max_terms] if isinstance(t, str) and 2 <= len(t) <= 48)
                       for group in facets if isinstance(group, list))
        if len(groups) != len(facets) or not all(groups):
            return False
        if groups not in self.matches:
            self.matches[groups] = self._disjoint(groups)
        return self.matches[groups]

    def _disjoint(self, groups):
        hits = []
        for index, group in enumerate(groups):
            start = len(hits)
            for term in group:
                for a, b in self.locations(term):
                    hits.append((a, b, index))
            if len(hits) == start:
                return False
        # A compound such as 请求用量 cannot also supply the 用量 facet.
        # Keep only the earliest ending interval for each subset.
        ends = {0: 0}
        full = (1 << len(groups)) - 1
        for a, b, index in sorted(hits):
            for mask, previous in list(ends.items()):
                if previous <= a:
                    nxt = mask | (1 << index)
                    if nxt == full:
                        return True
                    ends[nxt] = min(ends.get(nxt, b), b)
        return False


def reviewed_subject(note,question,body,*,matcher=None):
    """Route only reviewed spans. Neither front matter nor lookup terms are evidence."""
    approval=note.get("_admission",{})
    proof=approval.get("evidence")
    if (approval.get("decision")!="accepted" or not isinstance(proof,dict) or
            proof.get("review_method")!="scoped_consumer_evidence" or
            canonical_scope(note["scope"]) in {"global","unknown"}):
        return False
    spans=proof.get("current_spans")
    rules=proof.get("lookup_terms")
    if not isinstance(spans,list) or not isinstance(rules,list):
        return False
    if matcher is None:matcher=ReviewMatcher(question)
    present={}
    for rule in rules[:8]:
        if not isinstance(rule,dict):
            continue
        i=rule.get("span")
        facets=rule.get("when")
        if (type(i) is not int or not 0<=i<len(spans) or not spans[i]
                or not isinstance(facets,list) or not 2<=len(facets)<=4):
            continue
        if matcher.accepts(facets):
            if i not in present:present[i]=spans[i] in body
            if present[i]:return True
    return False


def actions(s):
    return {action for action, terms in ACTIONS.items() if any(t in s for t in terms)}


@dataclass(frozen=True)
class Task:
    question: str
    stage: str
    terms: frozenset
    workspace: str
    explicit: bool
    anchors: tuple = ()

    @classmethod
    def from_prompt(cls, question, scope, stage=None):
        from memory_runtime import tokens, literal_anchors
        q = unicodedata.normalize("NFKC", question).casefold()
        workspace = PurePosixPath(canonical_scope(scope)).name.removeprefix("project:")
        inferred = actions(q)
        op = stage or next((k for k in ACTIONS if k in inferred), "")
        if not stage and op in {"","verify"} and (
                ("代码实现" in q and any(v in q for v in ("完成","做完","开始","继续"))) or
                ("推送" in q and any(v in q for v in ("代码","分支","实现","提交","git")))):
            op="code"
        words=subject(q,workspace) if op=="research" else q
        terms = distinctive(set(tokens(words)) - COMMON - set(tokens(workspace)))
        anchors = literal_anchors(question)
        return cls(q, op, frozenset(terms), workspace, bool(anchors or _EXPLICIT_RE.search(question)), anchors)

    @cached_property
    def wanted(self):
        return domains(self.question)

    @cached_property
    def matcher(self):
        return ReviewMatcher(self.question)

    def allows_automatic(self, note):
        """An optional source-bound review can narrow delivery, never grant access.

        Each alternative needs independent signals (e.g. a subject AND its intended
        use). A company in a list or a literal search hit alone is insufficient.
        """
        review = note.get("_admission", {})
        proof = review.get("evidence")
        if not isinstance(proof, dict) or "automatic_when" not in proof:
            return True
        alternatives = proof["automatic_when"]
        if review.get("decision") != "accepted" or not isinstance(alternatives, list) or len(alternatives) > 8:
            return False
        exclusions = proof.get("automatic_exclude", [])
        if (not isinstance(exclusions, list) or len(exclusions) > 32 or
                any(not isinstance(term, str) or not 2 <= len(term) <= 48 or self.matcher.locations(term)
                    for term in exclusions)):
            return False
        return any(isinstance(groups, list) and 2 <= len(groups) <= 4
                   and all(isinstance(group, list) and 1 <= len(group) <= 32 for group in groups)
                   and self.matcher.accepts(groups, max_terms=32) for groups in alternatives)

    @cached_property
    def named_subject(self):
        return bool(_SUBJECT_RE.search(subject(self.question,self.workspace)))

    def prior(self, note, body):
        if self.stage != "research" or self.explicit or canonical_scope(note["scope"]) == "global":
            return False
        folded=body.casefold()
        if NEGATIVE_ADOPTION.search(folded):
            return False
        wanted = self.wanted
        if wanted:
            actual = domains(note["title"].casefold()+" "+folded)
            if not wanted.intersection(actual) and (actual or not wanted.intersection(domains("记忆"))):
                return False
        elif self.named_subject:
            from memory_runtime import tokens
            if not (self.terms-WEAK).intersection(tokens(note["title"]+" "+body)):
                return False
        if any(phrase in folded for phrase in PRIOR):
            return True
        from knowledge_facts import ADOPTIONS, clause
        detail=clause(body)
        return bool(detail and detail.predicate in ADOPTIONS)

    def workflow(self,note,body):
        from memory_runtime import tokens
        if self.stage!="code" or not self.workspace or canonical_scope(note["scope"])!="global":
            return False
        text=(note["title"]+" "+body).casefold()
        return self.workspace in tokens(text) and self.stage in actions(text)

    def relevance(self, note, body, count=1, *, semantic=False, reviewed=False):
        from memory_runtime import tokens
        folded=body.casefold()
        title=note["title"].casefold()
        topical=self.terms.intersection(tokens(body))
        titles=self.terms.intersection(tokens(title))
        matched=topical|titles
        if not self.explicit and not reviewed and archive_overlap(self.question,title+" "+folded,matched):
            return None
        current=actions(folded)
        prior=self.prior(note,body)
        same_operation=self.stage in current or self.stage in actions(title)
        mandatory=any(marker in folded for marker in MUST)
        global_note=canonical_scope(note["scope"])=="global"
        # Global workflow preferences can be triggered by the active workspace
        # and an operation. Project evidence always needs a subject match.
        workflow=self.workflow(note,body)
        strong={w for w in matched-WEAK if w.isascii() and len(w)>=3}
        if self.explicit:
            if count>1 and not topical:
                return None
            # Quoting an item should not pull every global list containing it
            # into the prompt. Keep literal tool paths and error identifiers.
            if global_note and not titles-WEAK and not workflow:
                if not any(anchor in folded.replace("\\", "/") for anchor in self.anchors):
                    return None
        elif not prior and not workflow and not reviewed:
            if self.stage=="research" and NEGATIVE_ADOPTION.search(folded) and not NEGATIVE_ADOPTION.search(self.question):
                if not strong:
                    return None
            if not semantic:
                if not matched-WEAK:
                    return None
                proof=note.get("_admission",{}).get("evidence")
                if (isinstance(proof,dict) and proof.get("review_method")=="scoped_consumer_evidence"
                        and proof.get("lookup_terms")):
                    # Reviewed technical excerpts have narrow applicability.
                    # Outside their declared use, require a distinctive identifier
                    # or enough of the actual title, never two incidental bigrams.
                    named=any("_" in w or len(w)>=9 for w in strong-COMMON_NAMES)
                    if not named and len(titles-WEAK)<3:
                        return None
                if len(matched)<2 and not strong and len(self.terms)>1:
                    specific=(global_note and (titles & GLOBAL_SUBJECTS or
                              (self.wanted&domains(title)) and titles) or
                              any(marker in self.question for marker in RELATED))
                    if not specific:
                        return None
                if count>1 and not topical and len(titles-WEAK)<2:
                    return None
            if global_note:
                wanted,actual=self.wanted,domains(title)
                if wanted and actual and not wanted.intersection(actual):
                    return None
                if not (len(titles-WEAK)>=2 or (titles and wanted.intersection(actual)) or
                        (strong-COMMON_NAMES).intersection(titles) or
                        titles.intersection(GLOBAL_SUBJECTS) or
                        ("推送" in titles and "完成" in matched)):
                    return None
        # Relevance must be established before an obligation or feedback can win.
        score=len(matched)+len(titles)+len(strong)
        if workflow:
            score=max(score,4)
        if reviewed:
            score+=6
        return (int(mandatory),int(prior),int(same_operation),score)


def prioritize(query, scope, by_id, order, ranks, reasons, topics, reviewed_ids=None):
    """Add omitted relevant project experience BEFORE native pagination."""
    task = Task.from_prompt(query,scope)
    if task.explicit or not scope:
        return order
    # A topical request can expand one semantic hop from a grounded lexical hit.
    # Neighbours are reselected from the exact same admitted, scoped view.
    if any(k in task.question for k in RELATED):
        seeds=set()
        for pid in order[:3]:
            note=by_id[pid]
            if ("keyword" in reasons[pid] and canonical_scope(note["scope"])!="global" and
                    task.relevance(note,note["content"])):
                seeds.update(topics.get(note["path"],()))
        for pid,note in by_id.items():
            shared=seeds.intersection(topics.get(note["path"],()))
            if shared and pid not in ranks:
                order.append(pid)
                ranks[pid]=1/(100+len(order))
                reasons[pid]={"topic":sorted(shared)}
    leading = []
    matcher=ReviewMatcher(task.question) if reviewed_ids is None else None
    for pid,note in by_id.items():
        prior=task.prior(note,note["content"])
        reviewed=pid in reviewed_ids if reviewed_ids is not None else reviewed_subject(
            note,task.question,note["content"],matcher=matcher)
        workflow=task.workflow(note,note["content"])
        if prior or reviewed or workflow:
            leading.append(pid)
            if prior:
                reasons.setdefault(pid,{})["intent"]="prior_experience"
            if workflow:
                reasons.setdefault(pid,{})["intent"]="project_workflow"
            if reviewed:
                reasons.setdefault(pid,{})["reviewed_subject"]=True
            ranks.setdefault(pid,0.0)
    if not leading:
        return order
    leading.sort(key=lambda pid:ranks[pid],reverse=True)
    promoted=set(leading)
    return leading+[pid for pid in order if pid not in promoted]
