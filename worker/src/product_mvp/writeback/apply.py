"""One atomic batch per attempt with explicit types and narrow field masks."""
from copy import deepcopy

def batch_body(plan,cells):
    requests=[]
    for cell in cells:
        value={'userEnteredValue':deepcopy(cell['value'])}
        mask='userEnteredValue'
        if 'backgroundColor' in cell:
            if cell['column']!='Weight': raise ValueError('FORMAT_OUTSIDE_WEIGHT')
            value['userEnteredFormat']={'backgroundColor':deepcopy(cell['backgroundColor'])}
            mask+=',userEnteredFormat.backgroundColor'
        row,col=cell['row']-1,cell['columnIndex']-1
        requests.append({'updateCells':{'range':{'sheetId':plan['request']['sheetId'],
            'startRowIndex':row,'endRowIndex':row+1,'startColumnIndex':col,'endColumnIndex':col+1},
            'rows':[{'values':[value]}],'fields':mask}})
    return {'requests':requests}

def apply(sheets,plan,cells):
    return sheets.batchUpdate(spreadsheetId=plan['request']['spreadsheetId'],body=batch_body(plan,cells))
