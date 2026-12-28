import {createElement} from 'react';
import {expect,test} from 'vitest';
import {renderToStaticMarkup} from 'react-dom/server';
import {InputAbsenceInformation} from './Result';

test('cabinet shows physical input absence and its explicit decision without approval actions',()=>{
 const html=renderToStaticMarkup(createElement(InputAbsenceInformation,{information:[{code:'ABSENT_FROM_INPUT',severity:'INFO',canonicalField:'Google Product Category',reason:'Погоджена відсутність',decisionRef:'лист366'}]}));
 expect(html).toContain('Колонка «Google Product Category» відсутня у вхідній таблиці.');
 expect(html).toContain('Погоджена відсутність');expect(html).toContain('Рішення: лист366');
 expect(html).not.toContain('<button');expect(html).not.toContain('ABSENT_FROM_INPUT');
 expect(renderToStaticMarkup(createElement(InputAbsenceInformation,{information:undefined}))).toBe('');
});
