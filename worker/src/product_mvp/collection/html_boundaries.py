"""Per-page immutable boundary index; never repair source text or infer quantities."""
import json
import hashlib
import math
import re
from urllib.parse import urljoin

from .html_extract import LEGACY_VERSION, VERSION_PAIRS, TEXT_BOUNDARY_TAGS, INERT

IDENTITY_LABELS = {'part #','part number','sku','mpn','model','model number'}
COMPLETE_ENDS = {'EXPLICIT_END_TAG','VOID_ELEMENT_END','SELF_CLOSING_END'}


def key(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False)


class _IntegerToken(str):
    pass


class _FloatToken(str):
    pass


def _literal_views(source,options):
    """Parse once; keep lexical projection and ordinary adapter numbers distinct."""
    if len(source)>options.get('max_structured_chars',1_000_000):raise ValueError('STRUCTURED_TEXT_LIMIT')
    depth=0;quoted=False;escaped=False
    for char in source:
        if quoted:
            if escaped:escaped=False
            elif char=='\\':escaped=True
            elif char=='"':quoted=False
        elif char=='"':quoted=True
        elif char in '[{':
            depth+=1
            if depth>options.get('max_structured_depth',64):raise ValueError('STRUCTURED_DEPTH_LIMIT')
        elif char in ']}':depth-=1
    pairs_count=0
    def pairs(items):
        nonlocal pairs_count
        result={}
        for name,value in items:
            pairs_count+=1
            if pairs_count>options.get('max_structured_nodes',20_000):raise ValueError('STRUCTURED_NODE_LIMIT')
            if name in result:raise ValueError('DUPLICATE_JSON_KEY')
            result[name]=value
        return result
    def constant(value):raise ValueError('NONFINITE_JSON_NUMBER')
    parsed=json.loads(source,object_pairs_hook=pairs,parse_constant=constant,
        parse_int=_IntegerToken,parse_float=_FloatToken)
    lexical={};ordinary={};pending=[(parsed,0,lexical,ordinary,'root')];count=0
    while pending:
        value,depth,left,right,name=pending.pop();count+=1
        if count>options.get('max_structured_nodes',20_000):raise ValueError('STRUCTURED_NODE_LIMIT')
        if isinstance(value,dict):
            if any(re.search('[\ud800-\udfff]',key) for key in value):raise ValueError('JSON_UNPAIRED_SURROGATE')
            left[name]={};right[name]={}
            pending.extend((item,depth+1,left[name],right[name],key) for key,item in reversed(list(value.items())))
        elif isinstance(value,list):
            left[name]=[None]*len(value);right[name]=[None]*len(value)
            pending.extend((value[i],depth+1,left[name],right[name],i) for i in range(len(value)-1,-1,-1))
        elif type(value) is _IntegerToken:
            left[name]=str(value);right[name]=int(value)
        elif type(value) is _FloatToken:
            left[name]=str(value);right[name]=float(value)
            if not math.isfinite(right[name]):raise ValueError('NONFINITE_JSON_NUMBER')
        else:
            if isinstance(value,str) and re.search('[\ud800-\udfff]',value):raise ValueError('JSON_UNPAIRED_SURROGATE')
            left[name]=right[name]=value
    return lexical['root'],ordinary['root']


class BoundaryIndex:
    def __init__(self, extraction, part, *, source_url=None, source_document=None, source_literals=None):
        from .html_dom_queries import _identity, _table_pairs, _visible, _chain, _dimension_tuple
        from product_mvp.fields.measurements.labels import normalize_label, weight_kind
        from product_mvp.fields.measurements.physical import AXES
        self.extraction, self.part = extraction, part
        from .html_causal_policy import selected
        self.causal = selected(extraction)
        self.legacy = extraction.get('version') == LEGACY_VERSION
        self.nodes = {n['nodeId']:n for n in extraction.get('dom',{}).get('nodes',())}
        # Reachability is independent of closing-tag completeness. An explicitly
        # closed JSON sibling remains usable beside a truncated table, but a
        # detached component cannot prove lineage through a fabricated parent.
        connected=set();pending=[0] if self.nodes.get(0,{}).get('tag')=='#document' and self.nodes[0].get('parentNodeId') is None else []
        while pending:
            nid=pending.pop()
            if nid in connected:continue
            connected.add(nid)
            pending.extend(c for c in self.nodes[nid].get('childNodeIds',())
                if c in self.nodes and self.nodes[c].get('parentNodeId')==nid)
        self.disconnected=set(self.nodes)-connected
        self.invalid_children={nid for nid,node in self.nodes.items()
            if len(node.get('childNodeIds',()))!=len(set(node.get('childNodeIds',())))
            or any(c not in self.nodes or self.nodes[c].get('parentNodeId')!=nid
                for c in node.get('childNodeIds',()))}
        self.states, self.raw_chars, colors = {}, {}, {}
        valid_version = (extraction.get('version'),extraction.get('dom',{}).get('version')) in VERSION_PAIRS
        # One postorder pass: complete subtree, semantic boundary, text fragments.
        for root in self.nodes:
            if root in self.states: continue
            stack=[(root,False)]
            while stack:
                nid,exit_node=stack.pop()
                if nid in self.states: continue
                node=self.nodes.get(nid)
                if node is None:
                    self.states[nid]=(False,False,0);continue
                if not exit_node:
                    if colors.get(nid)==1:
                        self.states[nid]=(False,False,0);continue
                    colors[nid]=1;stack.append((nid,True))
                    stack.extend((c,False) for c in reversed(node.get('childNodeIds',())))
                    continue
                loc=node.get('locator',{})
                complete=(nid in connected and nid not in self.invalid_children and valid_version and loc.get('domVersion')==extraction['dom']['version']
                    and loc.get('inputSha256')==extraction.get('bodySha256')
                    and loc.get('captureSha256')==extraction.get('captureOriginalSha256')
                    and loc.get('endStatus') in COMPLETE_ENDS)
                parent=self.nodes.get(node.get('parentNodeId'))
                if node.get('parentNodeId') is not None:
                    complete=complete and parent is not None and nid in parent.get('childNodeIds',())
                boundary=False;fragments=sum(bool(v.strip()) for v in node.get('directText',()))
                raw_chars=sum(len(v) for v in node.get('directText',()))
                for child_id in node.get('childNodeIds',()):
                    child=self.nodes.get(child_id,{})
                    good,split,count=self.states.get(child_id,(False,False,0))
                    complete=complete and good and child.get('parentNodeId')==nid
                    raw_chars+=self.raw_chars.get(child_id,0)
                    if child.get('tag') in INERT:
                        if self.legacy and self.raw_chars.get(child_id,0):
                            boundary=True;fragments+=count
                        continue
                    boundary=boundary or split or child.get('tag')=='br' or child.get('tag') in TEXT_BOUNDARY_TAGS
                    fragments+=count
                self.states[nid]=(complete,boundary,fragments);self.raw_chars[nid]=raw_chars;colors[nid]=2
        indexed=dict(extraction,_bridge_nodes=self.nodes)
        self.matches,self.product_ids,self.mixed_products=_identity(indexed,part) if self.nodes else ([],set(),False)
        self.pairs,self.table_issues=_table_pairs(indexed,part) if self.nodes else ([],[])
        self.identity_issue=None;self.value_issues={};self.targets={}
        self.fact_locations={};self.profile_locations={};self.profile_conflicts=set();self.json_objects={};self.uris={};self.identity_urls=set()
        self._source_literals={} if source_literals is None else source_literals
        self.source_url=source_url or extraction.get('captureRef',{}).get('sourceUrl','')
        self.identity_urls.add(self.source_url)
        def target(loc,label,value,identity=False):
            reason=self.value_issue(loc,label,value,identity)
            if reason:
                if identity:self.identity_issue=self.identity_issue or reason
                else:self.value_issues[loc.get('nodeId')]=reason
            self.targets.setdefault(loc.get('nodeId'),[]).append((label,value))
        for label,value,cell in self.pairs:
            target(cell['locator'],label,value,normalize_label(label) in IDENTITY_LABELS)
            self.fact_locations.setdefault(key(('Specification',{'parameter':label,'value':value},f'{label}: {value}')),[]).append(cell['locator'])
            kind=weight_kind(label);axis=AXES.get(normalize_label(label))
            name='Weight' if kind else axis.title() if axis in {'length','width','height'} else None
            if name:self.fact_locations.setdefault(key((name,value,f'{label}: {value}')),[]).append(cell['locator'])
            if normalize_label(label).startswith(('dimensions','overall dimensions','product dimensions')):
                for axis_name,component in _dimension_tuple(label,value):
                    self.fact_locations.setdefault(key((axis_name,component,f'{label}: {value}')),[]).append(cell['locator'])
            from product_mvp.fields.unit_of_measure import LABELS,normalize_explicit_unit
            if normalize_label(label) in LABELS|{'unit','package quantity'}:
                normalized=normalize_explicit_unit(value) if normalize_label(label)!='package quantity' else None
                self.fact_locations.setdefault(key(('Unit of Measure',normalized or value,f'{label}: {value}')),[]).append(cell['locator'])
        for obs in extraction.get('observations',()):
            if not _visible(indexed,obs):continue
            loc=obs.get('locator',{});label=normalize_label(obs.get('rawLabel') or '');value=obs.get('rawValue')
            identity=label in IDENTITY_LABELS
            if identity or obs.get('channel')=='dom' and label:
                target(loc,label,value,identity)
            if obs.get('channel')=='dom' and obs.get('rawLabel') and isinstance(value,str):
                raw_label=obs['rawLabel']
                self.fact_locations.setdefault(key(('Specification',{'parameter':raw_label,'value':value},f'{raw_label}: {value}')),[]).append(loc)
                kind=weight_kind(raw_label);axis=AXES.get(normalize_label(raw_label))
                name='Weight' if kind else axis.title() if axis in {'length','width','height'} else None
                if name:self.fact_locations.setdefault(key((name,value,f'{raw_label}: {value}')),[]).append(loc)
            names=[]
            if loc.get('propertyPointer','').endswith('/brand/name') or label=='brand':names=['Brand Name']
            elif label in {'name','title'}:names=['Name']
            elif label in {'description','og:description'}:names=['Description']
            elif label in {'model','mpn'}:names=['Model #']
            elif obs.get('channel')=='text' and obs.get('textRole')=='HEADING' and next(_chain(indexed,loc),{}).get('tag')=='h1':names=['Name']
            for name in names:
                self.fact_locations.setdefault(key((name,value,value)),[]).append(loc)
                if isinstance(value,str):
                    # Existing Merrill _add_simple_evidence cleans whitespace and
                    # prefixes its source label, then _provenance truncates it.
                    from product_mvp.adapters.merrill import _clean_text,_excerpt
                    clean=_clean_text(value)
                    label={'Name':'name','Description':'description','Brand Name':'brand','Model #':'model'}[name]
                    self.fact_locations.setdefault(key((name,clean,_excerpt(f'{label}: {clean}'))),[]).append(loc)
            if isinstance(value,str) and label in {'image','url','contenturl','og:image'}:
                self.add_uri(value,loc)
            if obs.get('structuredObjectId') in self.product_ids and label=='url' and isinstance(value,str):
                self.identity_urls.add(urljoin(self.source_url,value))
        for table in extraction.get('tables',()):
            if not _visible(indexed,table):continue
            cells=table.get('cells',());first=min(cells,key=lambda c:(c['row'],c['column'])) if cells else None
            header=[c for c in cells if first and c['row']==first['row']]
            row_matrix=first and normalize_label(first['rawText']) in IDENTITY_LABELS and all(c['tag']=='th' for c in header)
            column_matrix=len(header)>2 or any(c['column']>0 and c['rawText'].strip().casefold()==part.strip().casefold() for c in header)
            for cell in cells:
                if (row_matrix and cell['row']>first['row'] and cell['column']==0
                        or not row_matrix and column_matrix and first and cell['row']==first['row'] and cell['tag']=='th' and cell['column']>0):
                    target(cell['locator'],'sku',cell['rawText'],True)
        for obj in extraction.get('structuredObjects',()):
            properties=obj.get('rawProperties')
            if isinstance(properties,dict):self.json_objects.setdefault(key(properties),[]).append(obj)
        for link in extraction.get('linkProposals',()):
            if _visible(indexed,link):
                for value in (link.get('rawUrl'),link.get('resolvedUrl')):
                    if isinstance(value,str):self.add_uri(value,link['locator'])
                if 'canonical' in str(link.get('rawAttributes',{}).get('rel','')).lower().split() and link.get('resolvedUrl'):
                    self.identity_urls.add(link['resolvedUrl'])
        # Do not turn an ambiguous Weight row into a sole accepted peer by
        # deleting it. Existing label semantics identify only the same parameter
        # / product axis; a compound Physical label never invents any axes.
        def parameter(label):
            normalized=normalize_label(label);kind=weight_kind(label)
            if kind:return ('weight','PRODUCT' if kind in {'NET','PLAIN'} else kind)
            axis=AXES.get(normalized)
            return ('axis',axis) if axis else ('parameter',normalized.rstrip(':'))
        quarantined={parameter(label):self.value_issues[nid] for nid,targets in self.targets.items()
            if nid in self.value_issues for label,_ in targets}
        for nid,targets in self.targets.items():
            for label,_ in targets:
                if parameter(label) in quarantined:
                    self.value_issues[nid]=quarantined[parameter(label)]
        if source_document is not None:
            self._profile_lineage(source_document)
        if not self.nodes or not self.matches:
            # Without exact retained identity lineage no downstream fact is safe.
            # A genuine no-match source remains the existing REVIEW/no-source path.
            if not self.nodes:self.identity_issue=self.dom_reason
        if self.causal:
            from .html_causal_policy import value_hold
            for obs in extraction.get('observations', ()):
                hold = value_hold(self.causal, obs.get('locator', {}))
                if hold: self.value_issues[obs['locator'].get('nodeId')] = hold
        self.microdata_owner = None
        if (self.causal is not None and not self.product_ids and not self.matches and not self.mixed_products and not self.identity_issue
                and not any(o.get('channel') == 'jsonld' and o.get('rawLabel') in {'sku','mpn','productID','model'}
                    and isinstance(o.get('rawValue'), (str,int)) and str(o['rawValue']).strip()
                    for o in extraction.get('observations', ()))):
            from .microdata_owner import resolve
            self.microdata_owner = resolve(extraction, self.nodes, part, causal=self.causal)

        self._fact_cells, self._fact_rows, self._fact_row_locs = {}, {}, {}
        for table in extraction.get('tables', ()):
            for cell in table.get('cells', ()):
                if not cell.get('cellId') or not table.get('tableId') or type(cell.get('row')) is not int:continue
                self._fact_cells[cell['cellId']] = (table,cell)
                self._fact_rows.setdefault((table['tableId'],cell['row']),[]).append(cell)
        for row_key,cells in self._fact_rows.items():
            rows = {next((n['nodeId'] for n in _chain(indexed,c['locator']) if n.get('tag') == 'tr'),None) for c in cells}
            self._fact_row_locs[row_key] = self.nodes[next(iter(rows))]['locator'] if len(rows) == 1 and None not in rows else None

    def _literal_json(self,document,text,node):
        """One bounded exact script parse, reusable only within the operation."""
        loc=node.get('locator',{})
        identity=(document.sha256,document.final_url,node['nodeId'],loc.get('startTagEnd'),loc.get('end'))
        if identity in self._source_literals:return self._source_literals[identity]
        self._source_literals[identity]=None
        if node.get('tag')!='script' or not self.states.get(node['nodeId'],(False,))[0]:return None
        start,end=loc.get('startTagEnd'),loc.get('end')
        if type(start) is not int or type(end) is not int or not 0<=start<end<=len(text):return None
        source=text[start:end];closing=re.search(r'</script\s*>\Z',source,re.I)
        if closing is None:return None
        source=source[:closing.start()]
        try:value=_literal_views(source,self.extraction.get('options',{}))
        except (ValueError,TypeError,RecursionError):return None
        self._source_literals[identity]=value
        return value

    @staticmethod
    def _pointer(value,pointer):
        if not isinstance(pointer,str) or pointer and not pointer.startswith('/') or re.search(r'~(?![01])',pointer):
            raise ValueError('JSON_POINTER_INVALID')
        for token in pointer[1:].split('/') if pointer else ():
            token=token.replace('~1','/').replace('~0','~')
            if isinstance(value,dict):value=value[token]
            elif isinstance(value,list) and re.fullmatch(r'0|[1-9][0-9]*',token):value=value[int(token)]
            else:raise ValueError('JSON_POINTER_INVALID')
        return value

    def _profile_lineage(self,document):
        """Map existing adapter transforms to exact immutable source spans."""
        from urllib.parse import urlsplit
        from .html_extract import _decode
        from product_mvp.adapters.merrill import _clean_text,_excerpt
        from product_mvp.adapters.merrill_scoped import full_descriptions
        if (urlsplit(document.final_url).hostname not in {'merrillmfg.com','www.merrillmfg.com'}
                or document.sha256!=self.extraction.get('bodySha256')
                or document.final_url!=self.source_url):return
        # The adapter's existing description parser uses this exact UTF-8 path.
        # Offsets are usable only when it matches the retained decoded model.
        text,encoding=_decode(document.body,self.extraction.get('captureRef',{}).get('declaredEncoding'))
        try:
            # Frozen tuples and decoded lists encode the same JSON arrays;
            # canonical JSON still distinguishes bool/int and rejects NaN.
            if key(encoding)!=key(self.extraction.get('encoding')):return
        except (TypeError,ValueError):return
        if text!=document.body.decode('utf-8',errors='replace'):return
        from .html_dom_queries import _chain,_visible
        indexed=dict(self.extraction,_bridge_nodes=self.nodes)
        # rawProperties deliberately replaces nested values with pointers. The
        # adapter identity cites the full literal record, so resolve that exact
        # retained Product pointer instead of comparing it to the projection.
        owners={item.get('structuredObjectId') for item in self.matches}&self.product_ids
        signatures={}
        for obj in self.extraction.get('structuredObjects',()):
            if obj.get('objectId') not in owners or obj.get('channel')!='jsonld':continue
            loc=obj.get('locator',{});node=self.nodes.get(loc.get('nodeId'),{})
            if 'ld+json' not in str(node.get('attributes',{}).get('type','')).lower():continue
            try:
                pointer=loc.get('propertyPointer')
                roots=self._literal_json(document,text,node)
                if roots is None:continue
                lexical=self._pointer(roots[0],pointer);record=self._pointer(roots[1],pointer)
                if not isinstance(lexical,dict) or not isinstance(record,dict):continue
                projection={name:({'propertyPointer':pointer+'/'+name.replace('~','~0').replace('/','~1')}
                    if isinstance(value,(dict,list)) else value) for name,value in lexical.items()}
                if projection!=obj.get('rawProperties') or not isinstance(record.get('sku'),str):continue
                from product_mvp.adapter_contract import part_numbers_match
                if not part_numbers_match(record['sku'],self.part):continue
                serialization=json.dumps(record,ensure_ascii=False,sort_keys=True)
                identity=key(('Part #',self.part,_excerpt(serialization),'json_ld'))
                signature=hashlib.sha256(serialization.encode()).hexdigest()
                if identity in signatures and signatures[identity]!=signature:self.profile_conflicts.add(identity)
                signatures[identity]=signature
                self.profile_locations.setdefault(identity,[]).append(loc)
            except (KeyError,IndexError,TypeError,ValueError):continue
        def description_root(node):
            attrs=node.get('attributes',{})
            return bool(set(str(attrs.get('class','')).split()) & {'description-component','product__description','product-description'}
                or attrs.get('itemprop')=='description')
        for node in self.nodes.values():
            if not description_root(node):continue
            loc=node.get('locator',{})
            chain=list(_chain(indexed,loc))
            if (not _visible(indexed,{'locator':loc}) or any(n.get('tag') in INERT for n in chain)
                    or any(description_root(n) for n in chain[1:])):continue
            if not self.states.get(node['nodeId'],(False,))[0]:continue
            start,end=loc.get('start'),loc.get('end')
            if type(start) is not int or type(end) is not int or not 0<=start<end<=len(text):continue
            for value in full_descriptions(text[start:end]):
                value=_clean_text(value)
                identity=key(('Description',value,_excerpt('full product description: '+value),'scoped_product_description'))
                self.profile_locations.setdefault(identity,[]).append(loc)

    @property
    def dom_reason(self):
        return 'LEGACY_HTML_TEXT_BOUNDARY_UNSAFE' if self.legacy else 'HTML_DOM_INCOMPLETE'

    def add_uri(self,value,locator):
        self.uris.setdefault(urljoin(self.source_url,value),[]).append(locator)

    def literal_locator(self,locator):
        if 'propertyPointer' in locator:return True
        attribute=locator.get('attribute')
        if attribute in {'itemprop','property'}:
            # These attributes name a property, not its value. raw_value() uses
            # mixed DOM text unless an explicit value-bearing attribute exists.
            attrs=self.nodes.get(locator.get('nodeId'),{}).get('attributes',{})
            return any(name in attrs for name in ('content','value','datetime','resource','href','src'))
        return attribute is not None

    def _causal_complete(self,locator):
        if not self.causal or locator.get('nodeId') not in self.causal['effectiveCompleteNodeIds']:return False
        root = self.nodes[self.causal['productNodeId']]['locator']
        return root['start'] <= locator.get('start', -1) <= locator.get('end', -1) <= root['end']

    def state(self,locator):
        complete,boundary,_=self.states.get(locator.get('nodeId'),(False,False,0))
        if not complete and not self._causal_complete(locator):return 'UNKNOWN'
        if self.literal_locator(locator):return 'SAFE'
        return 'UNSAFE' if boundary else 'SAFE'

    def value_issue(self,locator,label,value,identity=False):
        from product_mvp.fields.measurements.labels import normalize_label,weight_kind
        from product_mvp.fields.measurements.physical import AXES
        complete,boundary,fragments=self.states.get(locator.get('nodeId'),(False,False,0))
        from .html_causal_policy import value_hold
        hold = value_hold(self.causal, locator)
        if hold:return hold
        if not complete and not self._causal_complete(locator):return self.dom_reason
        scalar=self.literal_locator(locator)
        if self.legacy:return 'LEGACY_HTML_TEXT_BOUNDARY_UNSAFE' if boundary and not scalar else None
        if scalar:return None
        multiline=isinstance(value,str) and (boundary and fragments>1 or len([v for v in value.splitlines() if v.strip()])>1)
        if multiline:
            if identity:return 'MULTILINE_IDENTITY_VALUE'
            name=normalize_label(label)
            if weight_kind(label) or AXES.get(name) or name.startswith(('dimensions','overall dimensions','product dimensions')) or name.rstrip(':') in {'physical','box qty','box quantity','package quantity'}:
                return 'MULTILINE_NUMERIC_VALUE'
        return None

    def table_fact_issue(self,label,cell):
        """The whole value row and every proved label/header row form one fact."""
        from .html_causal_policy import value_hold
        entry = self._fact_cells.get(cell.get('cellId'))
        if entry is None or entry[1].get('locator') != cell.get('locator'):
            return 'CAUSAL_TABLE_ROW_UNPROVEN'
        table, cell = entry
        tid = table['tableId']; row_key = (tid,cell.get('row'))
        row = self._fact_rows.get(row_key, ())
        first_key = (tid,min(c['row'] for c in table.get('cells', ())))
        first = self._fact_rows.get(first_key, ())
        headers = []
        for cid in cell.get('headerCellIds', ()):
            item = self._fact_cells.get(cid)
            if item is None or item[0]['tableId'] != tid:return 'CAUSAL_TABLE_HEADER_UNPROVEN'
            headers.append(item[1])
        labels = {c['cellId']:c for c in row if c.get('column') == 0 and c.get('rawText') == label}
        labels.update({c['cellId']:c for c in headers if c.get('rawText') == label})
        if first and all(c.get('tag') == 'th' for c in first):
            labels.update({c['cellId']:c for c in first if c.get('column') == cell.get('column') and c.get('rawText') == label})
        if len(labels) != 1:return 'CAUSAL_TABLE_LABEL_UNPROVEN'
        dependencies = {row_key, (tid,next(iter(labels.values()))['row'])}
        dependencies.update((tid,c['row']) for c in headers)
        if len(first) > 2 or first and all(c.get('tag') == 'th' for c in first):dependencies.add(first_key)
        for key in dependencies:
            loc = self._fact_row_locs.get(key)
            if not loc or loc.get('endStatus') != 'EXPLICIT_END_TAG':return 'CAUSAL_TABLE_ROW_UNPROVEN'
            hold = value_hold(self.causal,loc)
            if hold:return hold
        return None

    def fact_state(self,fact):
        method=str(fact.get('method') or '')
        prefix='m02_html_extract_v1' if self.legacy else 'm02_html_extract_v2'
        if method!=prefix and not method.startswith((prefix+':',prefix+';')):return 'UNKNOWN'
        if fact.get('sourceSha256')!=self.extraction.get('bodySha256'):return 'UNKNOWN'
        if fact.get('sourceUrl') and self.source_url and fact['sourceUrl']!=self.source_url:return 'UNKNOWN'
        transform=method[len(prefix)+1:] if method.startswith(prefix+':') else ''
        profile_key=key((fact.get('name'),fact.get('value'),fact.get('excerpt'),transform))
        if profile_key in self.profile_conflicts:return 'UNKNOWN'
        profile=self.profile_locations.get(profile_key,[])
        if profile:
            return 'SAFE' if all(self.states.get(loc.get('nodeId'),(False,))[0] for loc in profile) else 'UNKNOWN'
        locations=self.fact_locations.get(key((fact.get('name'),fact.get('value'),fact.get('excerpt'))),[])
        if fact.get('name')=='Manuf Link':
            if self.identity_issue:return 'UNSAFE'
            if fact.get('value') not in self.identity_urls:return 'UNKNOWN'
            matches = self.matches
            if not matches and self.microdata_owner and self.microdata_owner['exact']:
                matches = self.microdata_owner['matches']
            locations=[o['locator'] for o in matches]
        if not locations:
            try:quoted=json.loads(fact.get('excerpt',''))
            except (TypeError,ValueError):quoted=None
            if isinstance(quoted,dict):
                properties={'Name':'name','Description':'description','Part #':'sku','Model #':'model'}
                prop=properties.get(fact.get('name'))
                if prop and quoted.get(prop)==fact.get('value'):
                    locations=[o['locator'] for o in self.json_objects.get(key(quoted),())]
        if not locations:return 'UNKNOWN'
        if self.microdata_owner and self.microdata_owner['exact'] and fact.get('name') == 'Specification':
            value = fact.get('value')
            if isinstance(value,dict):
                for _,cell in self._fact_cells.values():
                    if cell.get('locator') in locations and self.table_fact_issue(value.get('parameter'),cell):return 'UNSAFE'
        states=[self.state(loc) for loc in locations]
        if any(state=='UNKNOWN' for state in states):return 'UNKNOWN'
        if self.legacy and any(state=='UNSAFE' for state in states):return 'UNSAFE'
        # V2 nonnumeric text can contain retained boundaries; unsafe numeric
        # roots are explicit in value_issues and cannot be accepted as a fact.
        if any(loc.get('nodeId') in self.value_issues for loc in locations):return 'UNSAFE'
        return 'SAFE'

    def asset_state(self,url):
        locations=self.uris.get(url,())
        if not locations:return 'UNKNOWN'
        if self.microdata_owner and self.microdata_owner['exact']:
            from .html_causal_policy import value_hold
            for loc in locations:
                node = self.nodes.get(loc.get('nodeId'))
                if node is None:return 'UNKNOWN'
                if value_hold(self.causal,loc):return 'UNSAFE'
                while node is not None:
                    if node.get('tag') in {'img','a','source'} and value_hold(self.causal,node.get('locator', {})):return 'UNSAFE'
                    node = self.nodes.get(node.get('parentNodeId'))
        return 'SAFE' if all(self.states.get(loc.get('nodeId'),(False,False,0))[0] for loc in locations) else 'UNKNOWN'

    def first_issue(self):
        return self.identity_issue or next(iter(self.value_issues.values()),None) or (self.dom_reason if self.disconnected or self.invalid_children else None)
