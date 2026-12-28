import { sameCell, type CellRef } from '../review/navigation';
import type { CellDetail } from '../review/types';
// Old details can remain in state for a render while a new selection starts loading.
export function currentPanelDetail(detail:CellDetail|null,selected:CellRef|null):CellDetail|null {
 return detail&&sameCell(detail.cell,selected)?detail:null;
}
