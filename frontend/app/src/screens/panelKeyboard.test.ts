import { expect, test } from 'vitest';
import { currentPanelDetail } from './panelKeyboard';
import { shortcutFor } from '../keys';
import type { CellDetail } from '../review/types';
const detail={cell:{rowId:'one',field:'Name'}} as CellDetail;
test('F6 is a direct pane shortcut, leaving modifiers and composing alone',()=>{
 const event={code:'F6',ctrlKey:false,metaKey:false,altKey:false,shiftKey:false,isComposing:false};
 expect(shortcutFor(event)).toBe('F6');
 for(const modifier of ['ctrlKey','metaKey','altKey','shiftKey','isComposing'])expect(shortcutFor({...event,[modifier]:true})).toBeNull();
});
test('only detail matching the current selected cell is exposed to focus and actions',()=>{
 expect(currentPanelDetail(detail,{rowId:'one',field:'Name'})).toBe(detail);
 expect(currentPanelDetail(detail,{rowId:'two',field:'Name'})).toBeNull();
 expect(currentPanelDetail(detail,{rowId:'one',field:'Weight'})).toBeNull();
 expect(currentPanelDetail(detail,null)).toBeNull();expect(currentPanelDetail(null,{rowId:'one',field:'Name'})).toBeNull();
});
