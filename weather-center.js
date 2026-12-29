/* National weather center — Google Search-style visual forecast card, backed by official/model feeds. */
(()=>{
'use strict';
const $=id=>document.getElementById(id);
const AREAS=['北海道','東北','東京','中部','北陸','関西','中国','四国','九州','沖縄'];
const RAIN_MAP_LAYOUT={
 '北海道':[82,12],'東北':[74,34],'東京':[67,52],'中部':[54,54],
 '北陸':[52,45],'関西':[45,60],'中国':[30,62],'四国':[39,70],
 '九州':[18,73],'沖縄':[7,94]
};
const MODEL_LABELS={jma_msm:'気象庁 MSM',ecmwf:'ECMWF IFS',gfs:'NOAA GFS',icon:'DWD ICON'};
const MODEL_ORDER=['ecmwf','jma_msm','gfs','icon'];
const PROVIDERS=[
 {id:'jma',name:'気象庁',kind:'公式予報・警報',url:'https://www.jma.go.jp/bosai/forecast/',role:'発表主体の公式予報・警報'},
 {id:'weathernews',name:'ウェザーニュース',kind:'WxTech公式API',url:'https://wxtech.weathernews.com/products/data/api/',role:'高解像度メッシュ予報（APIキー必要）'},
 {id:'yahoo',name:'Yahoo!天気',kind:'公式降水ナウキャストAPI',url:'https://developer.yahoo.co.jp/webapi/map/openlocalplatform/v1/weather.html',role:'降水ナウキャスト（APIキー必要）'},
 {id:'open_meteo',name:'Open-Meteo',kind:'数値予報モデル集約',url:'https://open-meteo.com/',role:'JMA・ECMWF・GFS・ICONのモデル出力'},
 {id:'met_no',name:'MET Norway',kind:'国家気象機関API',url:'https://api.met.no/weatherapi/locationforecast/2.0/documentation',role:'独立した国家気象機関の予報'},
 {id:'jwa',name:'日本気象協会 / tenki.jp',kind:'契約API',url:'https://weather-jwa.jp/service/weather_api',role:'Weather Data API契約が必要。tenki.jp画面の自動取得は行いません'}
];
const METRICS={
 temperature:{label:'気温',key:'temperature_2m',unit:'°C',digits:1,summary:'時間ごとの気温予報'},
 precipitation:{label:'降水',key:'precipitation',unit:'mm',digits:1,summary:'時間ごとの予想降水量'},
 wind:{label:'風',key:'wind_speed_10m',unit:'m/s',digits:1,summary:'時間ごとの風速予報'},
 humidity:{label:'湿度',key:'relative_humidity_2m',unit:'%',digits:0,summary:'時間ごとの相対湿度予報'}
};
let data=null,area='東京',busy=false,promise=null;
let selectedForecastDate='',selectedMetric='temperature',selectedRainHour='',
const n=(v,d=1)=>v===null||v===undefined||v===''||!Number.isFinite(Number(v))?'—':Number(v).toLocaleString('ja-JP',{maximumFractionDigits:d,minimumFractionDigits:d});
const s=(v,otherwise='—')=>v===null||v===undefined||v===''?otherwise:String(v);
const stamp=v=>{if(!v)return '—';const m=String(v).match(/(\d{2})-(\d{2})[T ](\d{2}):?(\d{2})?/);return m?m[1]+'/'+m[2]+' '+m[3]+(m[4]?':'+m[4]:''):String(v)};
const region=()=>data?.regions?.find(x=>x.area===area)||null;
const provider=id=>data?.providers?.[id]||{};
const FRESHNESS_LIMIT_MINUTES={jma:90,open_meteo:90,met_no:240,yahoo:25,weathernews:60,jwa:1440};
const PRIMARY_FORECAST_SOURCES=['jma','open_meteo','met_no'];
const QUALITY_SOURCE_IDS=['jma','open_meteo','met_no','yahoo'];
function providerFreshness(id){
 const p=provider(id),statusCode=p.status;
 if(statusCode==='not_configured')return {state:'unavailable',label:'未接続',ageMinutes:null};
 if(statusCode==='contract_required')return {state:'unavailable',label:'契約が必要',ageMinutes:null};
 if(statusCode==='error')return {state:'error',label:'取得失敗',ageMinutes:null};
 if(statusCode==='stale')return {state:'stale',label:'前回値',ageMinutes:null};
 const checked=Date.parse(p.checkedAt||'');
 if(!Number.isFinite(checked))return {state:'unknown',label:'確認時刻不明',ageMinutes:null};
 const ageMinutes=(Date.now()-checked)/60000,limit=FRESHNESS_LIMIT_MINUTES[id]||120;
 if(ageMinutes< -5)return {state:'clock',label:'時刻異常',ageMinutes};
 if(ageMinutes>limit*2)return {state:'stale',label:'古いデータ',ageMinutes};
 if(ageMinutes>limit)return {state:'delayed',label:'更新遅れ',ageMinutes};
 if(statusCode==='partial')return {state:'partial',label:'一部取得',ageMinutes};
 return {state:'fresh',label:'更新正常',ageMinutes};
}
function ageLabel(minutes){
 if(minutes===null||minutes===undefined||!Number.isFinite(minutes))return '確認時刻不明';
 if(minutes<0)return '時刻が未来です';
 if(minutes<1)return '1分未満前';
 if(minutes<60)return '約'+Math.floor(minutes)+'分前';
 return '約'+Math.floor(minutes/60)+'時間'+Math.floor(minutes%60)+'分前';
}
function modelRangeForDate(date){
 const source=models(),rows=MODEL_ORDER.map(id=>({id,model:source[id],day:(source[id]?.daily||[]).find(item=>item.date===date)})).filter(item=>item.day);
 const specs=[
  {key:'temperature_2m_max',label:'最高気温',unit:'°C',digits:1},
  {key:'temperature_2m_min',label:'最低気温',unit:'°C',digits:1},
  {key:'precipitation_sum',label:'日雨量',unit:'mm',digits:1},
  {key:'wind_speed_10m_max',label:'最大風速',unit:'m/s',digits:1}
 ];
 const ranges=specs.map(spec=>{
  const values=rows.map(item=>item.day[spec.key]).filter(value=>value!==null&&value!==undefined&&value!==''&&Number.isFinite(Number(value))).map(Number);
  return {label:spec.label,unit:spec.unit,digits:spec.digits,count:values.length,min:values.length?Math.min(...values):null,max:values.length?Math.max(...values):null,spread:values.length>1?Math.max(...values)-Math.min(...values):0};
 });
 const temperatureSpread=Math.max(ranges[0].spread,ranges[1].spread),windSpread=ranges[3].spread;
 const enough=ranges.some(item=>item.count>=2);
 const level=!enough?'insufficient':temperatureSpread>=4||windSpread>=8?'wide':temperatureSpread>=2||windSpread>=4?'mixed':'tight';
 const labels={insufficient:'比較データ不足',wide:'モデル間の差が大きい',mixed:'モデル間に差がある',tight:'モデル間の差は比較的小さい'};
 return {date,modelCount:rows.length,ranges,level,label:labels[level]};
}

function node(parent,tag,cls,text){const el=document.createElement(tag);if(cls)el.className=cls;if(text!==undefined)el.textContent=text;parent.appendChild(el);return el}
function jstToday(){return new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date())}
function rowDate(row){
 const raw=String(row?.time||'');
 if(!raw)return '';
 if(/Z$|[+-]\d{2}:\d{2}$/.test(raw)){
  const d=new Date(raw);if(!Number.isFinite(d.getTime()))return raw.slice(0,10);
  return new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit'}).format(d);
 }
 return raw.slice(0,10);
}
function rowHour(row){
 const raw=String(row?.time||'');
 if(!raw)return '—';
 if(/Z$|[+-]\d{2}:\d{2}$/.test(raw)){
  const d=new Date(raw);return Number.isFinite(d.getTime())?new Intl.DateTimeFormat('ja-JP',{timeZone:'Asia/Tokyo',hour:'2-digit',hourCycle:'h23'}).format(d)+'時':'—';
 }
 const match=raw.match(/T(\d{2}):/);return match?String(Number(match[1]))+'時':'—';
}
function day(v){return v?new Date(String(v)+'T12:00:00+09:00').toLocaleDateString('ja-JP',{month:'numeric',day:'numeric',weekday:'short',timeZone:'Asia/Tokyo'}):'—'}
function weatherCodeLabel(code){
 const c=Number(code);
 if(!Number.isFinite(c))return '天気予報';
 // JMA 2xx codes 202/203 describe cloudy weather including rain.
 if([202,203].includes(c))return 'くもり・雨';
 if(c>=100&&c<1000){const group=Math.floor(c/100);return group===1?'晴れ':group===2?'くもり':group===3?'雨':group===4?'雪':'天気予報'}
 if(c===0)return '快晴';
 if(c===1)return 'おおむね晴れ';
 if(c===2)return '晴れ時々くもり';
 if(c===3)return 'くもり';
 if(c===45||c===48)return '霧';
 if([51,53,55,56,57].includes(c))return '霧雨';
 if([61,63,65,66,67].includes(c))return c===61?'弱い雨':c===65?'強い雨':'雨';
 if([71,73,75,77,85,86].includes(c))return '雪';
 if([80,81,82].includes(c))return 'にわか雨';
 if([95,96,99].includes(c))return '雷雨';
 return '天気予報';
}
function weatherGlyph(code,symbol,precipitation=0,pop=0,kindOverride=null){
 if(kindOverride){const icons={clear:'☀️',partly:'🌤️',cloud:'☁️',rain:'🌧️',snow:'🌨️',fog:'🌫️',thunder:'⛈️'};if(icons[kindOverride])return icons[kindOverride]}
 const label=String(symbol||'').toLowerCase(),c=Number(code),amount=Number(precipitation),chance=Number(pop);
 if(label.includes('thunder')||label.includes('雷')||[95,96,99].includes(c))return '⛈️';
 if(label.includes('snow')||label.includes('sleet')||label.includes('雪')||[71,73,75,77,85,86].includes(c))return '🌨️';
 const rainCode=[51,53,55,56,57,61,63,65,66,67,80,81,82,202,203].includes(c)||(c>=300&&c<400);
 if(label.includes('rain')||label.includes('drizzle')||label.includes('shower')||label.includes('雨')||rainCode||(Number.isFinite(amount)&&amount>=0.05)||(Number.isFinite(chance)&&chance>=50))return '🌧️';
 if(label.includes('fog')||label.includes('霧')||c===45||c===48)return '🌫️';
 if(label.includes('cloud')||label.includes('曇')||c===3||(c>=200&&c<300))return '☁️';
 if(Number.isFinite(c)&&c>=100&&c<1000){const group=Math.floor(c/100);return group===1?'🌤️':group===2?'☁️':group===3?'🌧️':group===4?'🌨️':'☀️'}
 if(c===2||c===1)return '🌤️';
 return '☀️';
}
function hourlyPrecipitation(row){
 const values=[row?.precipitation,row?.rain,row?.showers]
  .filter(value=>value!==null&&value!==undefined&&value!=='')
  .map(Number).filter(Number.isFinite);
 return values.length?Math.max(...values):null;
}
function hourlyWeatherKind(row){
 const code=row?.weather_code??row?.weatherCode??row?.code;
 return conditionKind(code,row?.weather,row?.symbol,hourlyPrecipitation(row),row?.precipitation_probability);
}
function dailyWeatherInfo(row){
 const date=row?.date||selectedForecastDate;
 const source=models(),primary=forecastModel();
 const primaryDay=(primary?.data?.daily||[]).find(item=>item.date===date);
 const hours=(primary?.data?.hourly||[]).filter(item=>rowDate(item)===date);
 const hourRainValues=hours.map(hourlyPrecipitation).filter(value=>value!==null);
 const hourRainTotal=hourRainValues.length?hourRainValues.reduce((sum,value)=>sum+Math.max(0,value),0):null;
 const rawDailyRain=primaryDay?.precipitation_sum??row?.precipitation_sum;
 const dailyRain=rawDailyRain!==null&&rawDailyRain!==undefined&&rawDailyRain!==''&&Number.isFinite(Number(rawDailyRain))?Math.max(0,Number(rawDailyRain)):null;
 const knownRainTotals=[dailyRain,hourRainTotal].filter(value=>value!==null);
 const rainTotal=knownRainTotals.length?Math.max(...knownRainTotals):null;
 const rawPop=row?.pop??row?.precipitation_probability_max??primaryDay?.precipitation_probability_max;
 const pop=rawPop===null||rawPop===undefined||rawPop===''||!Number.isFinite(Number(rawPop))?null:Number(rawPop);
 const rainHourKeys=new Set();let modelRainChance=false;
 // Rain presence is checked across all models, while displayed POP and rainfall total stay tied to the official/primary forecast source.
 for(const id of MODEL_ORDER){
  const model=source[id];if(!model)continue;
  const dayRow=(model.daily||[]).find(item=>item.date===date);
  const chance=Number(dayRow?.precipitation_probability_max);
  if(Number.isFinite(chance)&&chance>=50)modelRainChance=true;
  const modelHours=(model.hourly||[]).filter(item=>rowDate(item)===date);
  modelHours.forEach(item=>{
   if(hourlyWeatherKind(item)==='rain'||hourlyPrecipitation(item)>=0.05||Number(item.precipitation_probability)>=50)rainHourKeys.add(String(item.time||rowHour(item)));
  });
 }
 const label=String(row?.weather||weatherCodeLabel(row?.weather_code??row?.weatherCode)||'天気予報').replace(/　/g,' ').replace(/\s+/g,' ').trim();
 const code=Number(row?.weather_code??row?.weatherCode);
 const codeKind=conditionKind(code,label,row?.symbol,0,pop);
 const textualRain=/雨|みぞれ|にわか|rain|shower/i.test(label)||[202,203].includes(code);
 const hasRain=textualRain||codeKind==='rain'||rainTotal>=0.05||rainHourKeys.size>0||modelRainChance||(Number.isFinite(pop)&&pop>=50);
 const kind=hasRain?'rain':codeKind;
 const period=label.match(/(未明|明け方|朝|昼前|昼過ぎ|夕方|夜)\s*(?:から|〜|後)\s*(未明|明け方|朝|昼前|昼過ぎ|夕方|夜)/);
 const description=textualRain?(period?period[1]+'〜'+period[2]+'は雨':/くもり|曇/.test(label)?'くもり・雨':'雨'):(hasRain?(rainHourKeys.size?'雨の時間あり':'雨の可能性'):(label==='天気予報'?conditionName(kind):label));
 return {kind,label:description,rainTotal,pop,rainHours:rainHourKeys.size,hours};
}
function conditionKind(code,text,symbol,precipitation=0,pop=0){
 const v=(String(text||'')+' '+String(symbol||'')).toLowerCase(),n=Number(code);
 if(/雷|thunder/.test(v)||[95,96,99].includes(n))return 'thunder';
 if(/雪|みぞれ|snow|sleet/.test(v)||[71,73,75,77,85,86].includes(n)||(n>=400&&n<500))return 'snow';
 if(/雨|霧雨|にわか|rain|drizzle|shower/.test(v)||[51,53,55,56,57,61,63,65,66,67,80,81,82,202,203].includes(n)||(n>=300&&n<400)||Number(precipitation)>=0.05||Number(pop)>=50)return 'rain';
 if(/霧|fog/.test(v)||n===45||n===48)return 'fog';
 if(/くもり|曇|cloud|overcast/.test(v))return /晴|sun/.test(v)?'partly':'cloud';
 if(/晴|快晴|sun|clear/.test(v))return 'clear';
 if(Number.isFinite(n)){if(n>=100&&n<200)return 'clear';if(n>=200&&n<300)return 'cloud';if(n===0||n===1)return 'clear';if(n===2)return 'partly';if(n===3)return 'cloud'}
 return 'cloud';
}
function conditionName(kind){return ({clear:'晴れ',partly:'晴れ間',cloud:'くもり',rain:'雨',snow:'雪',fog:'霧',thunder:'雷雨'})[kind]||'天気予報';}
function weatherSequence(row,info){
 const text=String(row?.weather||'').replace(/　/g,' ');
 const found=[];
 const patterns=[[/快晴|晴れ|晴(?!れ間)/g,'clear'],[/くもり|曇り|曇/g,'cloud'],[/みぞれ|雨|にわか/g,'rain'],[/雪/g,'snow'],[/雷/g,'thunder'],[/霧/g,'fog']];
 patterns.forEach(([regex,kind])=>{let match;while((match=regex.exec(text))!==null)found.push({at:match.index,kind})});
 found.sort((a,b)=>a.at-b.at);
 const ordered=[...new Set(found.map(item=>item.kind))];
 if(/時々|時どき|一時/.test(text)&&ordered.length>1){
  const first=ordered[0],second=ordered[1];
  if((first==='clear'&&second==='cloud')||(first==='cloud'&&second==='clear'))return ['partly'];
 }
 if(ordered.length>1)return ordered.slice(0,3);
 const model=forecastModel(),rows=(model?.data?.hourly||[]).filter(item=>rowDate(item)===(row?.date||selectedForecastDate));
 const hourly=[];
 rows.forEach(item=>{const kind=hourlyWeatherKind(item);if(hourly[hourly.length-1]!==kind)hourly.push(kind)});
 const compact=hourly.filter((kind,index)=>index===0||kind!==hourly[index-1]);
 if(compact.length>1)return compact.slice(0,3);
 return [info?.kind||conditionKind(row?.weather_code??row?.weatherCode,text,'',0,info?.pop)];
}
function renderWeatherFlow(host,row,info,extraClass=''){
 host.className=('weather-weather-flow '+extraClass).trim();host.replaceChildren();
 const sequence=weatherSequence(row,info);
 sequence.forEach((kind,index)=>{
  if(index)node(host,'span','weather-flow-arrow','→');
  const icon=node(host,'span','weather-flow-icon',weatherGlyph(null,'',0,0,kind));
  icon.setAttribute('aria-label',conditionName(kind));
 });
 host.setAttribute('aria-label',sequence.map(conditionName).join('から'));
}

function regionPrimaryModel(regionData){
 const source=regionData?.sources?.open_meteo?.models||{};
 for(const id of MODEL_ORDER){
  const model=source[id];
  if(model?.current||model?.hourly?.length||model?.daily?.length)return {id,name:MODEL_LABELS[id]||id,data:model};
 }
 return null;
}
function windDirectionLabel(value){
 const degrees=Number(value);
 if(value===null||value===undefined||value===''||!Number.isFinite(degrees))return '—';
 return ['北','北北東','北東','東北東','東','東南東','南東','南南東','南','南南西','南西','西南西','西','西北西','北西','北北西'][Math.round(((degrees%360)+360)%360/22.5)%16];
}
function renderNationalOverview(){
 const host=$('weatherNationalOverview');if(!host)return;
 host.replaceChildren();
 const regions=Array.isArray(data?.regions)?data.regions:[];
 if(!regions.length){node(host,'div','weather-empty','全国の地点データを取得しています。');return}
 regions.forEach(item=>{
  const model=regionPrimaryModel(item),now=model?.data?.current||{},today=(model?.data?.daily||[]).find(row=>row.date===jstToday())||item.sources?.jma?.daily?.[0]||{};
  const temp=now.temperature_2m??now.temperature??today.temperature_2m_max??today.maxTemp;
  const code=now.weather_code??today.weather_code??today.weatherCode;
  const condition=conditionKind(code,today.weather||'','',now.precipitation??null,now.precipitation_probability??null);
  const button=node(host,'button','weather-national-card'+(item.area===area?' is-selected':''),'');
  button.type='button';button.dataset.weatherArea=item.area;button.setAttribute('aria-pressed',String(item.area===area));
  button.setAttribute('aria-label',item.area+' '+String(item.city||'')+'、'+(temp===null||temp===undefined?'気温未取得':n(temp,0)+'度')+'、'+conditionName(condition)+'。この地点を表示');
  node(button,'span','weather-national-area',item.area);
  node(button,'span','weather-national-city',s(item.city,'地点'));
  const main=node(button,'span','weather-national-main');
  node(main,'span','weather-national-icon',weatherGlyph(code,today.weather||'',now.precipitation??null,now.precipitation_probability??null,condition));
  node(main,'strong','weather-national-temp',temp===null||temp===undefined?'—':n(temp,0)+'°');
  node(button,'span','weather-national-condition',today.weather||conditionName(condition));
  const wind=now.wind_speed_10m??now.windSpeed;
  const gust=now.wind_gusts_10m??now.windGusts;
  node(button,'small','weather-national-wind','風 '+n(wind,0)+' m/s'+(gust!==null&&gust!==undefined?' · 瞬間 '+n(gust,0):''));
  button.addEventListener('click',()=>{
   area=item.area;const select=$('weatherArea');if(select)select.value=area;
   selectedForecastDate=jstToday();selectedRainHour='';
   render();
  });
 });
}
function yahooTimeMs(value){
 const match=String(value||'').match(/^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})$/);
 if(!match)return null;
 return Date.UTC(Number(match[1]),Number(match[2])-1,Number(match[3]),Number(match[4])-9,Number(match[5]));
}
function yahooRainItems(regionData){
 const raw=regionData?.sources?.yahoo?.rainNowcast;
 return (Array.isArray(raw)?raw:[]).map(item=>({...item,_time:yahooTimeMs(item?.time),rainfall:item?.rainfall===null||item?.rainfall===undefined||item?.rainfall===''?null:Number(item.rainfall)}))
  .filter(item=>item._time!==null&&item.rainfall!==null&&Number.isFinite(item.rainfall)).sort((a,b)=>a._time-b._time);
}
function yahooRainSummary(regionData){
 const items=yahooRainItems(regionData),observations=items.filter(item=>item.type==='observation'),forecasts=items.filter(item=>item.type==='forecast');
 const latest=observations[observations.length-1]||null,ageMinutes=latest?(Date.now()-latest._time)/60000:Infinity;
 const fresh=!!latest&&ageMinutes>=-5&&ageMinutes<=35,current=fresh?latest.rainfall:null;
 const atMinute=minutes=>{
  if(!fresh)return null;
  const target=latest._time+minutes*60000;
  const near=forecasts.filter(item=>item._time>latest._time).sort((a,b)=>Math.abs(a._time-target)-Math.abs(b._time-target))[0];
  return near&&Math.abs(near._time-target)<=6*60000?near:null;
 };
 const at30=atMinute(30),at60=atMinute(60);
 const nextHour=fresh?forecasts.filter(item=>{const offset=(item._time-latest._time)/60000;return offset>=10&&offset<=60;}):[];
 const peak=nextHour.reduce((best,item)=>!best||item.rainfall>best.rainfall?item:best,null);
 const increase=peak&&current!==null?peak.rainfall-current:null,approaching=!!peak&&current!==null&&peak.rainfall>=1&&increase>=1;
 const historyStart=observations[0]||null,historySpan=latest&&historyStart?(latest._time-historyStart._time)/60000:0;
 let trend='insufficient',trendDelta=null;
 if(historyStart&&latest&&historySpan>=90){trendDelta=latest.rainfall-historyStart.rainfall;trend=trendDelta>=0.5?'rising':trendDelta<=-0.5?'falling':'steady';}
 return {items,observations,forecasts,latest,fresh,current,at30:at30?.rainfall??null,at60:at60?.rainfall??null,peak,increase,approaching,historyStart,historySpan,trend,trendDelta,ageMinutes};
}
function rainIntensityClass(value){
 if(value===null||value===undefined||!Number.isFinite(Number(value)))return 'is-no-data';
 const v=Number(value);if(v<0.1)return 'is-dry';if(v<1)return 'is-drizzle';if(v<5)return 'is-light';if(v<10)return 'is-moderate';if(v<20)return 'is-heavy';return 'is-very-heavy';
}
function rainText(value){return value===null||value===undefined||!Number.isFinite(Number(value))?'—':n(value,2)+' mm/h';}
function rainClock(item){const value=String(item?.time||'');return value.length>=12?value.slice(8,10)+':'+value.slice(10,12):'—';}
function selectRainArea(areaName){
 if(!AREAS.includes(areaName))return;
 area=areaName;const select=$('weatherArea');if(select)select.value=area;selectedForecastDate=jstToday();selectedRainHour='';render();
}
function renderYahooNowcast(){
 const host=$('weatherYahooNowcast');if(!host)return;host.replaceChildren();
 const source=region()?.sources?.yahoo||{},valid=yahooRainItems(region());
 if(source.status!=='ok'||!valid.length){node(host,'div','weather-empty',source.status==='error'?'Yahoo!降水ナウキャストを取得できません。':'Yahoo!降水ナウキャストのデータを待っています。');return;}
 const max=Math.max(1,...valid.map(item=>Math.max(0,item.rainfall)));
 const header=node(host,'div','weather-yahoo-nowcast-summary');
 node(header,'b','','過去2時間の実測〜60分先の予測');
 node(header,'small','','最終取得 '+stamp(source.checkedAt)+' · '+rainClock(valid[0])+'〜'+rainClock(valid[valid.length-1]));
 const timeline=node(host,'div','weather-yahoo-nowcast-timeline'),latestObservation=valid.filter(item=>item.type==='observation').slice(-1)[0];
 valid.forEach(item=>{
  const hour=rainClock(item),isLatest=item===latestObservation;
  const card=node(timeline,'div','weather-yahoo-nowcast-item'+(item.type==='observation'?' is-observation':'')+(isLatest?' is-latest':''));
  node(card,'span','weather-yahoo-nowcast-time',(isLatest?'最新実測 ':item.type==='observation'?'実測 ':'予測 ')+hour);
  const track=node(card,'span','weather-yahoo-nowcast-track'),bar=node(track,'i','weather-yahoo-nowcast-bar');
  bar.style.height=Math.max(item.rainfall>0?5:2,item.rainfall/max*100)+'%';
  node(card,'b','weather-yahoo-nowcast-value',n(item.rainfall,2));
  node(card,'small','weather-yahoo-nowcast-type',item.type==='observation'?'観測':'予測');
  card.setAttribute('aria-label',hour+'、'+(item.type==='observation'?'実測':'予測')+'、降水強度 '+n(item.rainfall,2)+' ミリ毎時');
 });
 const stats=yahooRainSummary(region()),footer=node(host,'div','weather-yahoo-nowcast-footer');
 node(footer,'span','','最新実測 '+rainText(stats.current));
 const future=stats.forecasts.filter(item=>stats.latest&&item._time>stats.latest._time);
 const peak=future.reduce((best,item)=>!best||item.rainfall>best.rainfall?item:best,null);
 node(footer,'span','','今後60分の予測ピーク '+(peak?rainText(peak.rainfall)+' · '+rainClock(peak):'—'));
}
function buildRainMapSilhouette(stage){
 const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg');
 svg.setAttribute('viewBox','0 0 600 480');svg.setAttribute('preserveAspectRatio','xMidYMid meet');svg.classList.add('weather-rain-map-silhouette');svg.setAttribute('aria-hidden','true');
 const paths=[
  'M 474 27 L 503 36 L 527 60 L 514 88 L 491 105 L 468 96 L 451 73 Z',
  'M 437 137 L 423 156 L 408 174 L 394 193 L 378 208 L 360 224 L 342 238 L 325 252 L 306 267 L 287 281 L 268 294 L 249 307 L 229 319 L 208 332 L 187 344 L 167 355 L 147 363 L 128 361 L 117 351 L 132 337 L 149 329 L 166 316 L 184 305 L 202 291 L 221 283 L 238 268 L 258 257 L 277 244 L 296 232 L 312 218 L 329 206 L 344 191 L 360 180 L 377 165 L 394 151 L 410 140 Z',
  'M 230 329 L 250 324 L 271 331 L 280 344 L 268 355 L 247 357 L 230 347 Z',
  'M 83 338 L 108 329 L 125 344 L 119 371 L 103 390 L 82 384 L 68 363 Z',
  'M 24 435 L 39 431 L 45 440 L 36 450 L 22 448 Z M 43 462 L 54 459 L 58 466 L 48 472 L 38 468 Z'
 ];
 paths.forEach(d=>{const path=document.createElementNS(ns,'path');path.setAttribute('d',d);path.setAttribute('class','weather-rain-map-land');svg.appendChild(path);});stage.appendChild(svg);
}
function renderRainIntelligence(){
 const alertHost=$('weatherRainAlerts'),mapHost=$('weatherRainMap'),rankingHost=$('weatherRainRankings'),trendHost=$('weatherRainTrend');
 if(!alertHost||!mapHost||!rankingHost||!trendHost)return;
 [alertHost,mapHost,rankingHost,trendHost].forEach(host=>host.replaceChildren());
 const regions=Array.isArray(data?.regions)?data.regions:[];
 const rows=AREAS.map((areaName,index)=>{
  const regionData=regions.find(item=>item.area===areaName)||null,summary=yahooRainSummary(regionData);
  return {area:areaName,index:index+1,summary,position:RAIN_MAP_LAYOUT[areaName]||[50,50]};
 });
 const currentCoverage=rows.filter(row=>row.summary.current!==null).length,futureCoverage30=rows.filter(row=>row.summary.at30!==null).length,futureCoverage60=rows.filter(row=>row.summary.at60!==null).length;
 const alerts=rows.filter(row=>row.summary.approaching).sort((a,b)=>(b.summary.increase||0)-(a.summary.increase||0));
 if(alerts.length){
  node(alertHost,'div','weather-rain-alert-heading','10〜60分以内に雨が強まる予測の地点');
  const list=node(alertHost,'div','weather-rain-alert-list');
  alerts.forEach(row=>{
   const button=node(list,'button','weather-rain-alert-card','');button.type='button';button.addEventListener('click',()=>selectRainArea(row.area));
   node(button,'b','',row.area);node(button,'strong','',rainText(row.summary.peak.rainfall));
   node(button,'small','','現在 '+rainText(row.summary.current)+' → '+rainClock(row.summary.peak)+' に上昇');
   node(button,'small','weather-rain-alert-delta','+'+n(row.summary.increase,2)+' mm/h');
  });
 }else{
  const message=currentCoverage===10?'確認できる10地点では、10〜60分以内に大きく強まる予測はありません。':'現在値を確認できた地点は '+currentCoverage+'/10。取得済み地点に強まりの条件を満たす予測はありません。未取得地点は判定対象外です。';
  node(alertHost,'div','weather-rain-no-alert',message);
 }
 node(alertHost,'small','weather-rain-rule','検出条件：予測ピークが現在より1.0 mm/h以上上昇し、ピークが1.0 mm/h以上。Yahoo!予測に基づく独自の目安で、気象庁の警報ではありません。');
 const stage=node(mapHost,'div','weather-rain-map-stage');buildRainMapSilhouette(stage);
 rows.forEach(row=>{
  const marker=node(stage,'button','weather-rain-map-marker '+rainIntensityClass(row.summary.current),'');marker.type='button';
  marker.style.left=row.position[0]+'%';marker.style.top=row.position[1]+'%';marker.title=row.area+'：'+rainText(row.summary.current);
  marker.setAttribute('aria-label',row.index+'番 '+row.area+'、現在 '+rainText(row.summary.current)+'。地点詳細を表示');
  node(marker,'span','weather-rain-map-number',String(row.index));marker.addEventListener('click',()=>selectRainArea(row.area));
 });
 const legend=node(mapHost,'div','weather-rain-legend');
 [['is-dry','0.0'],['is-drizzle','0.1〜0.9'],['is-light','1〜4.9'],['is-moderate','5〜9.9'],['is-heavy','10〜19.9'],['is-very-heavy','20以上'],['is-no-data','欠測']].forEach(([cls,label])=>{
  const item=node(legend,'span','weather-rain-legend-item');node(item,'i','weather-rain-swatch '+cls);node(item,'small','',label);
 });
 node(mapHost,'small','weather-rain-map-note','10地点の代表地点データです。地点間を補間した連続雨量分布ではありません。番号は下の一覧と対応します。');
 const mapValues=node(mapHost,'div','weather-rain-map-values');
 rows.forEach(row=>{
  const button=node(mapValues,'button','weather-rain-map-row '+rainIntensityClass(row.summary.current),'');button.type='button';button.addEventListener('click',()=>selectRainArea(row.area));
  node(button,'span','weather-rain-map-index',String(row.index));node(button,'b','',row.area);node(button,'strong','',rainText(row.summary.current));
 });
 [
  {label:'現在',key:'current',coverage:currentCoverage},
  {label:'30分後',key:'at30',coverage:futureCoverage30},
  {label:'60分後',key:'at60',coverage:futureCoverage60}
 ].forEach(set=>{
  const panel=node(rankingHost,'section','weather-rain-rank-panel');node(panel,'h4','',set.label+'の降水強度ランキング');
  node(panel,'small','weather-rain-rank-coverage','順位対象 '+set.coverage+'/10地点');
  const list=node(panel,'ol','weather-rain-rank-list'),ranked=rows.filter(row=>row.summary[set.key]!==null).sort((a,b)=>b.summary[set.key]-a.summary[set.key]);
  if(!ranked.length){node(list,'li','weather-empty','予測データなし');return;}
  ranked.forEach((row,index)=>{
   const item=node(list,'li','weather-rain-rank-row');node(item,'span','weather-rain-rank-number',String(index+1));
   node(item,'b','',row.area);node(item,'strong','',rainText(row.summary[set.key]));item.setAttribute('aria-label',(index+1)+'位 '+row.area+' '+rainText(row.summary[set.key]));
  });
  if(ranked.length<10)node(panel,'small','weather-rain-rank-note','未取得地点は順位に含めていません。');
 });
 rows.forEach(row=>{
  const card=node(trendHost,'button','weather-rain-trend-card '+(row.summary.trend==='rising'?'is-rising':row.summary.trend==='falling'?'is-falling':row.summary.trend==='steady'?'is-steady':'is-insufficient'),'');
  card.type='button';card.addEventListener('click',()=>selectRainArea(row.area));
  const label=row.summary.trend==='rising'?'強まっている':row.summary.trend==='falling'?'弱まっている':row.summary.trend==='steady'?'大きな変化なし':'比較データ不足';
  node(card,'span','weather-rain-trend-area',row.area);node(card,'b','weather-rain-trend-label',label);
  if(row.summary.historyStart&&row.summary.latest&&row.summary.historySpan>=90){
   const delta=row.summary.trendDelta,sign=delta>0?'+':'';
   node(card,'span','weather-rain-trend-values','約'+Math.round(row.summary.historySpan)+'分：'+rainText(row.summary.historyStart.rainfall)+' → '+rainText(row.summary.latest.rainfall));
   node(card,'strong','weather-rain-trend-delta',sign+n(delta,2)+' mm/h');
  }else{
   node(card,'span','weather-rain-trend-values','過去2時間の実測点が90分以上そろっていません。');node(card,'strong','weather-rain-trend-delta','—');
  }
 });
 node(trendHost,'small','weather-rain-trend-rule','過去2時間の最初と最新の実測値を比較。差が+0.5 mm/h以上なら強まり、−0.5 mm/h以下なら弱まり、その間は大きな変化なしと表示します。90分未満の履歴は判定しません。');
}
function status(v){return ({ok:['取得済み','good'],partial:['一部取得','warn'],stale:['前回値','warn'],error:['取得エラー','bad'],not_configured:['APIキー未設定','muted'],contract_required:['契約が必要','muted']})[v]||['状態確認中','muted']}
function models(){
 const source=region()?.sources?.open_meteo?.models||{};
 return source;
}
function forecastModel(){
 const source=models();
 for(const id of MODEL_ORDER){const model=source[id];if(model?.hourly?.length||model?.current||model?.daily?.length)return {id,name:MODEL_LABELS[id]||id,data:model}}
 return null;
}
function current(){
 const src=region()?.sources||{};
 if(src.weathernews?.status==='ok'&&src.weathernews.current)return {name:'ウェザーニュース',data:src.weathernews.current,kind:'provider'};
 const model=forecastModel();
 if(model?.data?.current)return {name:model.name,data:model.data.current,kind:'model',model};
 if(src.met_no?.current)return {name:'MET Norway',data:src.met_no.current,kind:'model'};
 const j=src.jma?.daily?.[0];
 if(j)return {name:'気象庁（当日予報）',data:j,kind:'jma'};
 return null;
}
function dailyRows(){
 const model=forecastModel(),modelDays=model?.data?.daily||[];
 const jmaDays=region()?.sources?.jma?.daily||[];
 const byDate=new Map();
 modelDays.forEach(row=>byDate.set(row.date,{...row}));
 jmaDays.forEach(row=>byDate.set(row.date,{...(byDate.get(row.date)||{}),...row,
  temperature_2m_max:row.maxTemp??byDate.get(row.date)?.temperature_2m_max,
  temperature_2m_min:row.minTemp??byDate.get(row.date)?.temperature_2m_min,
  weather:row.weather||byDate.get(row.date)?.weather,
  weather_code:row.weatherCode??byDate.get(row.date)?.weather_code,
  precipitation_probability_max:row.pop??byDate.get(row.date)?.precipitation_probability_max
 }));
 return [...byDate.values()].filter(row=>row.date).sort((a,b)=>String(a.date).localeCompare(String(b.date))).slice(0,7);
}
function selectedDay(){
 const rows=dailyRows();
 return rows.find(row=>row.date===selectedForecastDate)||rows.find(row=>row.date===jstToday())||rows[0]||null;
}
function selectedDayHourlyRows(){
 return (forecastModel()?.data?.hourly||[])
  .filter(row=>rowDate(row)===selectedForecastDate)
  .slice()
  .sort((a,b)=>String(a.time||'').localeCompare(String(b.time||'')));
}
function forecastNumber(row,key){
 const value=row?.[key];
 return value===null||value===undefined||value===''||!Number.isFinite(Number(value))?null:Number(value);
}
function rain24Amount(row){
 for(const key of ['precipitation','rain','showers']){
  const value=forecastNumber(row,key);
  if(value!==null)return Math.max(0,value);
 }
 return null;
}
function rain24Hour(row){
 const raw=String(row?.time||'');
 if(/Z$|[+-]\d{2}:\d{2}$/.test(raw)){
  const date=new Date(raw);
  return Number.isFinite(date.getTime())?new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Tokyo',hour:'2-digit',hourCycle:'h23'}).format(date):'--';
 }
 const match=raw.match(/T(\d{2}):/);
 return match?match[1]:'--';
}
function jstClockParts(){
 const parts=new Intl.DateTimeFormat('en-GB',{
  timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit',
  hour:'2-digit',minute:'2-digit',hourCycle:'h23'
 }).formatToParts(new Date());
 return Object.fromEntries(parts.map(part=>[part.type,part.value]));
}
function currentRain24Slot(rows){
 if(selectedForecastDate!==jstToday()||!rows.length)return -1;
 const now=jstClockParts(),hour=Number(now.hour),minute=Number(now.minute);
 const rowIndex=rows.findIndex(row=>Number(rain24Hour(row))===hour);
 return rowIndex<0?-1:rowIndex*2+(minute>=30?1:0);
}
function rain24SelectionText(row,modelName,slotIndex){
 if(!row)return '時間帯を選択すると降水量と降水確率を表示します。';
 const hour=rain24Hour(row),minute=slotIndex%2?'30':'00',amount=rain24Amount(row),pop=forecastNumber(row,'precipitation_probability');
 return hour+':'+minute+'選択 · 対象 '+hour+':00〜'+String((Number(hour)+1)%24).padStart(2,'0')+':00 · 1時間降水量 '+
  (amount===null?'—':n(amount,1)+' mm')+' · 降水確率 '+(pop===null?'—':n(pop,0)+'%')+' · '+modelName;
}
function renderRain24Hours(){
 const host=$('weatherRain24Hours'),stats=$('weatherRain24Stats'),meta=$('weatherRain24Meta'),selected=$('weatherRain24Selected');
 if(!host||!stats||!meta||!selected)return;
 host.replaceChildren();stats.replaceChildren();
 const rows=selectedDayHourlyRows().slice(0,24),model=forecastModel(),modelName=model?.name||'数値予報モデル';
 const validAmounts=rows.map(row=>rain24Amount(row)).filter(value=>value!==null);
 const validPops=rows.map(row=>forecastNumber(row,'precipitation_probability')).filter(value=>value!==null);
 const total=rows.length===24&&validAmounts.length===24?validAmounts.reduce((sum,value)=>sum+value,0):null;
 const maxAmount=validAmounts.length?Math.max(...validAmounts):null,maxPop=validPops.length?Math.max(...validPops):null,slotCount=Math.min(48,rows.length*2);
 meta.textContent=day(selectedForecastDate)+' · '+modelName+' · '+slotCount+'/48コマ';
 [['24時間合計',total===null?'—':n(total,1)+' mm'],['1時間最大',maxAmount===null?'—':n(maxAmount,1)+' mm'],['最大降水確率',maxPop===null?'—':n(maxPop,0)+'%']].forEach(([label,value])=>{const item=node(stats,'div','weather-rain24-stat');node(item,'span','',label);node(item,'b','',value)});
 if(!rows.length){node(host,'div','weather-empty','選択日の時間別降水データがありません。予報データの更新をお待ちください。');selected.textContent='降水の時間別データは未取得です。';return}
 const scaleMax=Math.max(1,...validAmounts),currentSlot=currentRain24Slot(rows);
 if(!Number.isInteger(selectedRainSlot)||selectedRainSlot<0||selectedRainSlot>=slotCount){
  selectedRainSlot=currentSlot>=0?currentSlot:0;
 }
 let currentButton=null;
 for(let slot=0;slot<slotCount;slot++){
  const row=rows[Math.floor(slot/2)],hour=rain24Hour(row),minute=slot%2?'30':'00',amount=rain24Amount(row),pop=forecastNumber(row,'precipitation_probability'),active=slot===selectedRainSlot,isCurrent=slot===currentSlot;
  const button=node(host,'button','weather-rain24-hour'+(active?' is-selected':'')+(isCurrent?' is-current-time':''),'');button.type='button';button.dataset.rain24Slot=String(slot);button.dataset.rain24Hour=String(row.time||hour);button.setAttribute('aria-pressed',String(active));
  if(isCurrent){button.dataset.currentTime='true';currentButton=button}
  button.setAttribute('aria-label',(isCurrent?'現在の時間帯、':'')+hour+':'+minute+'の選択、対象1時間の降水量 '+(amount===null?'未取得':n(amount,1)+'ミリ')+'、降水確率 '+(pop===null?'未取得':n(pop,0)+'パーセント'));
  node(button,'span','weather-rain24-time',isCurrent?'現在 '+hour+':'+minute:hour+':'+minute);const track=node(button,'span','weather-rain24-track'),bar=node(track,'i','weather-rain24-bar');
  bar.style.height=amount===null?'0%':Math.max(amount>0?5:0,amount/scaleMax*100)+'%';if(amount!==null&&amount>=0.1)button.classList.add('has-rain');node(button,'span','weather-rain24-mm',amount===null?'—':amount.toFixed(1));
  button.addEventListener('click',()=>{selectedRainSlot=slot;host.querySelectorAll('.weather-rain24-hour').forEach(item=>{const chosen=Number(item.dataset.rain24Slot)===selectedRainSlot;item.classList.toggle('is-selected',chosen);item.setAttribute('aria-pressed',String(chosen))});selected.textContent=rain24SelectionText(row,modelName,slot)});
 }
 const chosen=rows[Math.floor(selectedRainSlot/2)];host.querySelectorAll('.weather-rain24-hour').forEach(item=>{const active=Number(item.dataset.rain24Slot)===selectedRainSlot;item.classList.toggle('is-selected',active);item.setAttribute('aria-pressed',String(active))});
 selected.textContent=rain24SelectionText(chosen,modelName,selectedRainSlot);
 if(currentButton){
  const itemRect=currentButton.getBoundingClientRect(),hostRect=host.getBoundingClientRect();
  const centeredLeft=host.scrollLeft+itemRect.left-hostRect.left-(host.clientWidth-itemRect.width)/2;
  host.scrollLeft=Math.max(0,centeredLeft);
 }
}
function scenePlan(dayRow){
 const rows=selectedForecastDate===jstToday()?selectedHourlyRows():selectedDayHourlyRows();
 if(rows.length){
  const first=rows[0],from=hourlyWeatherKind(first);
  const change=rows.slice(1).find(row=>hourlyWeatherKind(row)!==from);
  if(change)return {from,to:hourlyWeatherKind(change),fromTime:rowHour(first),toTime:rowHour(change),transition:true};
  return {from,to:from,fromTime:rowHour(first),toTime:'',transition:false};
 }
 const info=dailyWeatherInfo(dayRow||{});
 return {from:info.kind,to:info.kind,fromTime:'',toTime:'',transition:false};
}
function addSceneLayer(scene,kind,phase){
 const layer=node(scene,'div','weather-scene-layer weather-scene-layer--'+phase);layer.setAttribute('aria-hidden','true');
 if(kind==='clear'||kind==='partly')node(layer,'i','weather-scene-sun');
 if(['partly','cloud','rain','snow','fog','thunder'].includes(kind))node(layer,'i','weather-scene-cloud');
 if(kind==='rain'||kind==='thunder'){const rain=node(layer,'span','weather-scene-rain');for(let i=0;i<5;i++)node(rain,'i','')}
 if(kind==='snow'){const snow=node(layer,'span','weather-scene-snow');for(let i=0;i<5;i++)node(snow,'i','')}
 if(kind==='thunder')node(layer,'i','weather-scene-lightning','⚡');if(kind==='fog')node(layer,'i','weather-scene-fog');
}
function renderWeatherScene(host,plan,date){
 host.replaceChildren();host.dataset.from=plan.from;host.dataset.to=plan.to;host.dataset.selectedDate=date;host.dataset.weatherKind=plan.to;host.classList.toggle('is-transition',plan.transition);
 if(plan.transition){addSceneLayer(host,plan.from,'from');addSceneLayer(host,plan.to,'to')}else addSceneLayer(host,plan.from,'static');
}
const AREA_COORDINATES={
 '北海道':[43.0618,141.3545],'東北':[38.2682,140.8694],'東京':[35.6812,139.7671],
 '中部':[35.1815,136.9066],'北陸':[36.5613,136.6562],'関西':[34.6937,135.5023],
 '中国':[34.3853,132.4553],'四国':[34.3428,134.0466],'九州':[33.5902,130.4017],'沖縄':[26.2124,127.6809]
};

let nowcastMode='observed',nowcastGeneration=0,nowcastLastKey='',nowcastLastAt=0;
let nowcastFrames=[],nowcastFrameIndex=0,nowcastZoom=9,nowcastExpanded=false,nowcastPlayback=null,nowcastRenderToken=0;
function nowcastStamp(value){
 const raw=String(value??'').trim();
 // JMA nowcast timestamps are YYYYMMDDHHmmss (14 digits, JST).
 // Remove separators first so ISO-like variants are accepted as well.
 const compact=raw.replace(/[^0-9]/g,'');
 if(compact.length>=12){
  const year=Number(compact.slice(0,4)),month=Number(compact.slice(4,6));
  const date=Number(compact.slice(6,8)),hour=Number(compact.slice(8,10));
  const minute=Number(compact.slice(10,12));
  const check=new Date(Date.UTC(year,month-1,date,hour,minute));
  if(month>=1&&month<=12&&date>=1&&date<=31&&hour<=23&&minute<=59&&
     check.getUTCFullYear()===year&&check.getUTCMonth()===month-1&&
     check.getUTCDate()===date&&check.getUTCHours()===hour&&check.getUTCMinutes()===minute){
   return String(month).padStart(2,'0')+'/'+String(date).padStart(2,'0')+' '+
    String(hour).padStart(2,'0')+':'+String(minute).padStart(2,'0');
  }
 }
 const parsed=new Date(raw);
 if(Number.isFinite(parsed.getTime())){
  return new Intl.DateTimeFormat('ja-JP',{
   timeZone:'Asia/Tokyo',month:'2-digit',day:'2-digit',
   hour:'2-digit',minute:'2-digit',hourCycle:'h23'
  }).format(parsed);
 }
 return '時刻不明';
}
function nowcastTimestampValue(value){
 const raw=String(value||'').replace(/[^0-9]/g,'');
 return raw.length>=12?Date.UTC(+raw.slice(0,4),+raw.slice(4,6)-1,+raw.slice(6,8),+raw.slice(8,10),+raw.slice(10,12)):NaN;
}
function nowcastMinutes(frame){
 const delta=(nowcastTimestampValue(frame?.validtime)-nowcastTimestampValue(frame?.basetime))/60000;
 return Number.isFinite(delta)?Math.round(delta):0;
}
function nowcastCurrentValue(){
 const parts=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).formatToParts(new Date());
 const values={};parts.forEach(part=>{values[part.type]=part.value});
 return Date.UTC(Number(values.year),Number(values.month)-1,Number(values.day),Number(values.hour),Number(values.minute),Number(values.second));
}
function nowcastIndexNearCurrent(frames,preferFuture=false){
 if(!Array.isArray(frames)||!frames.length)return 0;
 const now=nowcastCurrentValue();let previous=-1,future=-1,previousTime=-Infinity,futureTime=Infinity;
 frames.forEach((frame,index)=>{
  const time=nowcastTimestampValue(frame?.validtime);if(!Number.isFinite(time))return;
  if(time<=now&&time>previousTime){previous=index;previousTime=time}
  if(time>=now&&time<futureTime){future=index;futureTime=time}
 });
 return preferFuture?(future>=0?future:previous>=0?previous:frames.length-1):(previous>=0?previous:future>=0?future:frames.length-1);
}
function dedupeNowcastFrames(frames){
 const latest=new Map();
 (Array.isArray(frames)?frames:[]).forEach(frame=>{
  if(!frame?.validtime||!frame?.basetime)return;
  const prior=latest.get(frame.validtime);
  if(!prior||nowcastTimestampValue(frame.basetime)>nowcastTimestampValue(prior.basetime))latest.set(frame.validtime,frame);
 });
 return [...latest.values()].sort((a,b)=>nowcastTimestampValue(a.validtime)-nowcastTimestampValue(b.validtime));
}
function nowcastFrameLabel(frame){
 if(!frame)return '時刻データなし';
 const minute=nowcastMinutes(frame);
 if(nowcastMode==='rain24')return '24時間雨量 · '+nowcastStamp(frame.validtime)+' · '+(nowcastFrameIndex+1)+'/'+nowcastFrames.length;
 if(nowcastMode==='shortterm')return '+'+Math.floor(minute/60)+'時間先 · '+nowcastStamp(frame.validtime);
 return nowcastMode==='forecast'?'+'+minute+'分 · '+nowcastStamp(frame.validtime):nowcastStamp(frame.validtime)+' · '+(nowcastFrameIndex+1)+'/'+nowcastFrames.length;
}
function stopNowcastPlayback(){
 if(nowcastPlayback){clearInterval(nowcastPlayback);nowcastPlayback=null}
 const button=$('weatherNowcastPlay');if(button)button.textContent='▶ 再生';
}
function updateNowcastControls(){
 const slider=$('weatherNowcastTime'),label=$('weatherNowcastTimeLabel'),prev=$('weatherNowcastPrev'),next=$('weatherNowcastNext');
 const frame=nowcastFrames[nowcastFrameIndex],step=nowcastMode==='shortterm'?'コマ':nowcastMode==='rain24'?'30分':'5分';
 if(slider){slider.min='0';slider.max=String(Math.max(0,nowcastFrames.length-1));slider.value=String(nowcastFrameIndex);slider.disabled=nowcastFrames.length<2}
 if(label)label.textContent=nowcastFrameLabel(frame);
 if(prev){prev.textContent='−'+step;prev.setAttribute('aria-label','前へ'+step);prev.disabled=nowcastFrames.length<2||nowcastFrameIndex<=0}
 if(next){next.textContent='＋'+step;next.setAttribute('aria-label','次へ'+step);next.disabled=nowcastFrames.length<2||nowcastFrameIndex>=nowcastFrames.length-1}
 const modalLabel=$('weatherNowcastModalStatus'),modeLabel=nowcastMode==='shortterm'?'今後の雨':nowcastMode==='rain24'?'過去24時間積算雨量':nowcastMode==='forecast'?'短時間予測':'実況解析';
 if(modalLabel)modalLabel.textContent=frame?modeLabel+' '+nowcastStamp(frame.validtime)+' / '+(nowcastFrameIndex+1)+' of '+nowcastFrames.length:'時刻データなし';
}
function setNowcastStatus(message){
 const inline=$('weatherNowcastStatus'),modal=$('weatherNowcastModalStatus');
 if(inline)inline.textContent=message;
 if(modal)modal.textContent=message;
}
function tilePosition(lat,lon,zoom){
 const count=2**zoom,latRad=lat*Math.PI/180,worldX=(lon+180)/360*count;
 const worldY=(1-Math.asinh(Math.tan(latRad))/Math.PI)/2*count;
 return {x:Math.floor(worldX),y:Math.floor(worldY),fx:worldX-Math.floor(worldX),fy:worldY-Math.floor(worldY)};
}
function drawNowcastFrame(index,zoom=nowcastExpanded?nowcastZoom:9,allowFallback=true){
 const host=$('weatherNowcastMap'),frame=nowcastFrames[index];
 if(!host||!frame)return;
 nowcastFrameIndex=Math.max(0,Math.min(index,nowcastFrames.length-1));
 const renderToken=++nowcastRenderToken,coordinates=AREA_COORDINATES[area]||AREA_COORDINATES['東京'];
 const pos=tilePosition(coordinates[0],coordinates[1],zoom);
 const isShortterm=nowcastMode==='shortterm',isRain24=nowcastMode==='rain24';
 const product=isShortterm?'rasrf':isRain24?'rasrf24h':'hrpns',member=(isShortterm||isRain24)?(frame.member||'none'):'none';
 const modeName=isShortterm?'今後の雨':isRain24?'過去24時間雨量':nowcastMode==='forecast'?'60分先予測':'実況解析';
 host.replaceChildren();host.dataset.zoom=String(zoom);host.dataset.validtime=frame.validtime;
 host.setAttribute('aria-label',area+' '+modeName+' '+nowcastStamp(frame.validtime));
 const grid=node(host,'div','weather-nowcast-grid');
 grid.dataset.basetime=frame.basetime;grid.dataset.validtime=frame.validtime;grid.dataset.overlayProduct=product;grid.dataset.zoom=String(zoom);
 let overlaySettled=0,baseSettled=0,overlayLoaded=0,overlayFailures=0,baseLoaded=0,baseFailures=0,finished=false;
 const finish=()=>{
  if(finished||overlaySettled<9||baseSettled<9)return;finished=true;
  if(renderToken!==nowcastRenderToken)return;
  if(overlayLoaded===0&&allowFallback&&zoom>8){
   setNowcastStatus('高解像度タイルを再確認中 · ズームを調整');
   if(nowcastExpanded){nowcastZoom=zoom-1;const label=$('weatherRadarZoomLabel');if(label)label.textContent='ズーム '+nowcastZoom;}
   drawNowcastFrame(nowcastFrameIndex,zoom-1,false);return;
  }
  const quality='雨雲 '+overlayLoaded+'/9 · 地図 '+baseLoaded+'/9';
  if(overlayLoaded===0)setNowcastStatus('雨雲タイルを取得できません · '+quality+' · 気象庁公式で確認してください');
  else if(overlayFailures>0||baseFailures>0)setNowcastStatus(quality+' · 欠損タイルあり');
  else setNowcastStatus((isShortterm?'今後の雨 ':isRain24?'過去24時間雨量 ':nowcastMode==='forecast'?'60分先予測 ':'実況 ')+nowcastStamp(frame.validtime)+' · '+quality+(isShortterm?' · 予報コマ':isRain24?' · 30分履歴':' · 5分刻み'));
 };
 for(let dy=-1;dy<=1;dy++)for(let dx=-1;dx<=1;dx++){
  const x=pos.x+dx,y=pos.y+dy,tile=node(grid,'div','weather-nowcast-tile');
  const base=node(tile,'img','weather-nowcast-base');base.alt='';base.decoding='async';base.loading='eager';base.draggable=false;
  base.onload=()=>{baseLoaded++;baseSettled++;finish()};
  base.onerror=()=>{baseFailures++;baseSettled++;finish()};
  base.src='https://cyberjapandata.gsi.go.jp/xyz/std/'+zoom+'/'+x+'/'+y+'.png';
  const overlay=node(tile,'img','weather-nowcast-overlay');overlay.alt='';overlay.decoding='async';overlay.loading='eager';overlay.draggable=false;
  overlay.onload=()=>{overlayLoaded++;overlaySettled++;finish()};
  overlay.onerror=()=>{overlayFailures++;overlay.classList.add('is-unavailable');overlaySettled++;finish()};
  overlay.src=(isShortterm||isRain24)?'https://www.jma.go.jp/bosai/jmatile/data/rasrf/'+frame.basetime+'/'+member+'/'+frame.validtime+'/surf/'+product+'/'+zoom+'/'+x+'/'+y+'.png':'https://www.jma.go.jp/bosai/jmatile/data/nowc/'+frame.basetime+'/none/'+frame.validtime+'/surf/hrpns/'+zoom+'/'+x+'/'+y+'.png';
 }
 const marker=node(grid,'span','weather-nowcast-marker','●');
 marker.style.left=((pos.fx+1)/3*100)+'%';marker.style.top=((pos.fy+1)/3*100)+'%';
 marker.setAttribute('aria-label',area+'の代表地点');
 updateNowcastControls();
 setNowcastStatus((isShortterm?'今後の雨 ':isRain24?'過去24時間雨量 ':nowcastMode==='forecast'?'60分先予測 ':'実況解析 ')+nowcastStamp(frame.validtime)+' · タイル取得中…');
 window.setTimeout(()=>{
  if(renderToken!==nowcastRenderToken||finished)return;
  const quality='雨雲 '+overlayLoaded+'/9 · 地図 '+baseLoaded+'/9';
  setNowcastStatus(overlayLoaded===0?'雨雲タイルの応答がありません · '+quality:quality+' · 読込に時間がかかっています');
 },6500);
}
function stepNowcast(delta){
 stopNowcastPlayback();
 const next=Math.max(0,Math.min(nowcastFrames.length-1,nowcastFrameIndex+delta));
 if(next!==nowcastFrameIndex)drawNowcastFrame(next);
}
function toggleNowcastPlayback(){
 if(nowcastPlayback){stopNowcastPlayback();return}
 if(nowcastFrames.length<2)return;
 if(nowcastFrameIndex>=nowcastFrames.length-1)drawNowcastFrame(0);
 const button=$('weatherNowcastPlay');if(button)button.textContent='Ⅱ 停止';
 nowcastPlayback=setInterval(()=>{
  if(nowcastFrameIndex>=nowcastFrames.length-1){stopNowcastPlayback();return}
  drawNowcastFrame(nowcastFrameIndex+1);
 },nowcastMode==='shortterm'?1100:750);
}
function setRadarExpanded(open){
 const modal=$('weatherRadarModal'),map=$('weatherNowcastMap'),timeline=$('weatherNowcastTimeline');
 if(!modal||!map||!timeline)return;
 if(open===nowcastExpanded)return;
 nowcastExpanded=open;stopNowcastPlayback();
 if(open){
  modal.hidden=false;document.body.classList.add('weather-radar-open');
  $('weatherNowcastExpandedMount')?.appendChild(map);
  $('weatherNowcastExpandedControls')?.appendChild(timeline);
  nowcastZoom=10;
  $('weatherRadarZoomLabel').textContent='ズーム '+nowcastZoom;
  $('weatherRadarClose')?.focus();
 }else{
  $('weatherNowcastMapInlineMount')?.appendChild(map);
  $('weatherNowcastTimelineHome')?.appendChild(timeline);
  modal.hidden=true;document.body.classList.remove('weather-radar-open');
  nowcastZoom=9;
  $('weatherNowcastExpand')?.focus();
 }
 if(nowcastFrames.length)drawNowcastFrame(nowcastFrameIndex,open?nowcastZoom:9);
}
function changeRadarZoom(delta){
 if(!nowcastExpanded)return;
 const next=Math.max(8,Math.min(12,nowcastZoom+delta));
 if(next===nowcastZoom)return;
 nowcastZoom=next;
 const label=$('weatherRadarZoomLabel');if(label)label.textContent='ズーム '+nowcastZoom;
 if(nowcastFrames.length)drawNowcastFrame(nowcastFrameIndex,nowcastZoom);
}
async function renderNowcast(force=false){
 const host=$('weatherNowcastMap'),statusNode=$('weatherNowcastStatus');
 if(!host||!statusNode)return;
 const key=area+':'+nowcastMode;
 if(!force&&key===nowcastLastKey&&Date.now()-nowcastLastAt<240000&&nowcastFrames.length)return;
 const generation=++nowcastGeneration;stopNowcastPlayback();nowcastFrames=[];updateNowcastControls();host.replaceChildren();setNowcastStatus('気象庁の最新時刻一覧を確認中…');
 try{
  const isShortterm=nowcastMode==='shortterm',isRain24=nowcastMode==='rain24';let available=[];
  if(isShortterm||isRain24){
   const response=await fetch('https://www.jma.go.jp/bosai/jmatile/data/rasrf/targetTimes.json',{cache:'no-store'});
   if(!response.ok)throw new Error('気象庁降水短時間予報の時刻データ HTTP '+response.status);
   const times=await response.json(),element=isRain24?'rasrf24h':'rasrf';
   const candidates=(Array.isArray(times)?times:[]).filter(frame=>frame?.basetime&&frame?.validtime&&Array.isArray(frame.elements)&&frame.elements.includes(element));
   if(isRain24){
    const latest=Math.max(...candidates.map(frame=>nowcastTimestampValue(frame.validtime)).filter(Number.isFinite)),byTime=new Map();
    candidates.forEach(frame=>{const valid=nowcastTimestampValue(frame.validtime),base=nowcastTimestampValue(frame.basetime),minute=String(frame.validtime).replace(/[^0-9]/g,'').slice(10,12);if(!Number.isFinite(valid)||valid>latest||valid>base||(minute!=='00'&&minute!=='30'))return;const previous=byTime.get(frame.validtime);if(!previous||base>nowcastTimestampValue(previous.basetime))byTime.set(frame.validtime,frame)});
    available=[...byTime.values()].sort((a,b)=>nowcastTimestampValue(a.validtime)-nowcastTimestampValue(b.validtime)).slice(-48);
   }else{
    const forecastRows=candidates.filter(frame=>nowcastTimestampValue(frame.validtime)>nowcastTimestampValue(frame.basetime));
    const latestForecastBase=Math.max(...forecastRows.map(frame=>nowcastTimestampValue(frame.basetime)).filter(Number.isFinite)),byTime=new Map();
    forecastRows.forEach(frame=>{
     const base=nowcastTimestampValue(frame.basetime),valid=nowcastTimestampValue(frame.validtime);
     if(!Number.isFinite(base)||!Number.isFinite(valid)||valid<=latestForecastBase||valid>base+15*60*60*1000)return;
     const previous=byTime.get(frame.validtime);
     if(!previous||base>nowcastTimestampValue(previous.basetime))byTime.set(frame.validtime,frame);
    });
    available=[...byTime.values()].sort((a,b)=>nowcastTimestampValue(a.validtime)-nowcastTimestampValue(b.validtime));
   }
  }else{
   const product=nowcastMode==='forecast'?'N2':'N1',response=await fetch('https://www.jma.go.jp/bosai/jmatile/data/nowc/targetTimes_'+product+'.json',{cache:'no-store'});
   if(!response.ok)throw new Error('気象庁ナウキャスト時刻データ HTTP '+response.status);
   const times=await response.json();available=dedupeNowcastFrames((Array.isArray(times)?times:[]).filter(frame=>frame?.basetime&&frame?.validtime&&Array.isArray(frame.elements)&&frame.elements.includes('hrpns')));
  }
  if(!available.length)throw new Error(isRain24?'24時間積算雨量の時刻データがありません':isShortterm?'今後の雨の予測時刻データがありません':'利用可能な高解像度降水ナウキャスト時刻がありません');
  if(generation!==nowcastGeneration)return;
  nowcastFrames=dedupeNowcastFrames(available);
  nowcastFrameIndex=nowcastIndexNearCurrent(nowcastFrames,nowcastMode==='forecast'||isShortterm);
  nowcastLastKey=key;nowcastLastAt=Date.now();updateNowcastControls();drawNowcastFrame(nowcastFrameIndex,nowcastExpanded?nowcastZoom:9);
 }catch(error){if(generation!==nowcastGeneration)return;host.replaceChildren();host.classList.add('is-fallback');node(host,'div','weather-nowcast-fallback','気象庁の雨雲画像を読み込めませんでした。公式ページで最新の降水分布を確認できます。');setNowcastStatus('気象庁の降水分布データに接続できません');nowcastLastKey='';console.warn('[PGM JMA nowcast]',error)}
}

function selectedHourlyRows(){
 const model=forecastModel();
 const rows=model?.data?.hourly||[];
 let result=rows.filter(row=>rowDate(row)===selectedForecastDate);
 if(selectedForecastDate===jstToday()){
  const hour=Number(new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Tokyo',hour:'2-digit',hourCycle:'h23'}).format(new Date()));
  const future=result.filter(row=>Number((String(row.time||'').match(/T(\d{2}):/)||[])[1]??'0')>=hour);
  if(future.length)result=future;
 }
 return result;
}
function renderSummary(){
 const primary=PRIMARY_FORECAST_SOURCES.map(id=>providerFreshness(id));
 const fresh=primary.filter(item=>item.state==='fresh').length;
 const delayed=primary.some(item=>['delayed','stale','error','clock'].includes(item.state));
 const rain=providerFreshness('yahoo');
 const rainLabel=rain.state==='fresh'?'雨情報も正常':rain.label;
 $('weatherLoadStatus').textContent=data?(delayed?'取得済み・更新遅れあり':'気象データ取得済み'):'データ未取得';
 $('weatherProviderSummary').textContent='予報 '+fresh+'/'+primary.length+'系統正常 · '+rainLabel;
 $('weatherLastUpdated').textContent=stamp(data?.updatedAt)+' JST';
 $('weatherSelectedPlace').textContent=area+' · '+s(region()?.city,'地点未設定');
 $('weatherSourceCount').textContent=fresh+'/'+primary.length+'予報系統 · 雨 '+rain.label;
}
function renderAlerts(){
 const host=$('weatherAlerts');host.replaceChildren();node(host,'b','','気象庁・気象警報／注意報');
 const j=region()?.sources?.jma,w=j?.alert||j?.warning;
 if(!j||j.status!=='ok'){node(host,'p','weather-alert-muted','気象庁の警報・注意報は未取得です。警報なしとは判断できません。');return}
 const publishedMs=w?.publishedAt?Date.parse(w.publishedAt):NaN;
 const ageHours=Number.isFinite(publishedMs)?(Date.now()-publishedMs)/3600000:null;
 const publicationFresh=ageHours!==null&&ageHours>=-6&&ageHours<=48;
 if(ageHours!==null&&!publicationFresh){
  node(host,'p','weather-alert-muted','警報データの公表時刻が古いため、現在も継続中か判定できません。最新の発表状況を公式ページで確認してください。');
  node(host,'small','weather-alert-meta','取得時刻 '+stamp(j.checkedAt)+' · 元発表 '+stamp(w.publishedAt));
 }else if(w?.headline?.trim()&&Number(w?.activeCount)>0){
  node(host,'p','weather-alert-text',w.headline);
  node(host,'small','weather-alert-meta','対象発表 '+Number(w.activeCount)+'件');
 }else if(Number(w?.activeCount)===0&&publicationFresh){
  node(host,'p','weather-alert-muted','確認時点で対象の警報・注意報は発表されていません。');
 }else{
  node(host,'p','weather-alert-muted','発表情報の内容・公表時刻を確認できません。警報なしとは断定しません。');
 }
 if(w?.scope)node(host,'small','weather-alert-muted',w.scope);
 if(w?.publishedAt&&publicationFresh)node(host,'small','weather-alert-meta','気象庁発表 '+stamp(w.publishedAt));
 const link=document.createElement('a');link.href=j.sourceUrl||'https://www.jma.go.jp/bosai/warning/';link.target='_blank';link.rel='noopener noreferrer';link.className='weather-alert-link';link.textContent='気象庁の最新発表を確認 ↗';host.appendChild(link);
}
function renderNow(){
 const host=$('weatherNow');host.replaceChildren();const today=jstToday(),isToday=selectedForecastDate===today,dayRow=selectedDay()||{};
 const picked=isToday?current():null,model=forecastModel(),hourly=selectedDayHourlyRows();
 if(!picked&&!dayRow.date){node(host,'div','weather-empty','利用可能な天気データがありません。情報源の接続状態を確認してください。');$('weatherNowSource').textContent='未取得';return}
 const d=picked?.data||{},temp=d.temperature??d.temperature_2m,feels=d.feelsLike??d.apparent_temperature,humidity=d.humidity??d.relative_humidity_2m,wind=d.windSpeed??d.wind_speed_10m;
 const dayInfo=dailyWeatherInfo(dayRow),plan=scenePlan(dayRow),mainKind=plan.transition?plan.to:plan.from;
 const root=node(host,'div','weather-google-current');root.dataset.selectedDate=selectedForecastDate||today;root.dataset.weatherKind=mainKind;
 const main=node(root,'div','weather-google-main'),copy=node(main,'div','weather-google-copy');
 node(copy,'div','weather-location-line',area+' · '+s(region()?.city,'地点')+' · '+day(selectedForecastDate));
 node(copy,'div','weather-current-label',isToday?'現在の予報目安':'選択日の予報');
 const tempLine=node(copy,'div','weather-current-temp'+(isToday?'':' is-range'));
 if(isToday&&temp!==undefined&&temp!==null){node(tempLine,'strong','',n(temp,1));node(tempLine,'span','','°C')}
 else{node(tempLine,'strong','',n(dayRow.temperature_2m_max,0)+'° / '+n(dayRow.temperature_2m_min,0)+'°');node(tempLine,'span','','最高 / 最低')}
 const flow=node(copy,'div','');renderWeatherFlow(flow,dayRow,dayInfo,'weather-weather-flow--hero');
 node(copy,'div','weather-current-condition',dayInfo.label);
 node(copy,'div','weather-current-feels',isToday?'体感 '+n(feels,1)+'°C':(plan.transition?plan.fromTime+' → '+(plan.toTime||''):'時間帯ごとの予報'));
 const meta=node(root,'div','weather-current-meta'+(isToday?' weather-current-meta--six':''));let metrics=[];
 if(isToday){
  const gust=d.windGusts??d.wind_gusts_10m,windDirection=d.windDirection??d.wind_direction_10m,precip=d.precipitation;
  metrics=[
   ['最高 / 最低',n(dayRow.temperature_2m_max,0)+'° / '+n(dayRow.temperature_2m_min,0)+'°'],
   ['体感温度',n(feels,1)+'°C'],
   ['湿度',n(humidity,0)+'%'],
   ['風速・風向',n(wind,1)+' m/s · '+windDirectionLabel(windDirection)],
   ['最大瞬間風速',n(gust,1)+' m/s'],
   ['現在の降水',n(precip,2)+' mm']
  ];
 }else{
  const temps=hourly.map(row=>Number(row.temperature_2m)).filter(Number.isFinite),average=temps.length?temps.reduce((sum,value)=>sum+value,0)/temps.length:null;
  metrics=[['平均気温',average===null?'—':n(average,1)+'°'],['降水確率',n(dayRow.precipitation_probability_max,0)+'%'],['予想雨量',n(dayInfo.rainTotal,1)+' mm'],['最大瞬間風速',n(dayRow.wind_gusts_10m_max??dayRow.wind_speed_10m_max,1)+' m/s']];
 }
 metrics.forEach(([labelText,value])=>{const card=node(meta,'div','weather-current-metric');node(card,'span','',labelText);node(card,'b','',value)});
 const note=isToday?(picked?.kind==='model'?'予報目安 · '+picked.name+' · 取得 '+stamp(picked.model?.data?.checkedAt||model?.data?.checkedAt):picked?.kind==='provider'?'提供元の予報値 · '+picked.name:'気象庁の地域予報'):'予報モデル · '+(model?.name||'取得済みデータ')+' · 対象 '+day(selectedForecastDate);
 node(root,'div','weather-current-source',note+' / 観測値ではなく予報情報を含みます');
 $('weatherNowSource').textContent=isToday?(picked?.name||'予報目安'):'選択日 · '+day(selectedForecastDate);
}
function renderHourly(){
 const host=$('weatherHourly');host.replaceChildren();
 const rows=selectedHourlyRows();
 const caption=$('weatherHourlyCaption');if(caption)caption.textContent=day(selectedForecastDate)+' · '+rows.length+'コマ';
 const detailDate=$('weatherDetailDate');if(detailDate)detailDate.textContent=day(selectedForecastDate);
 if(!rows.length){node(host,'div','weather-empty','選択日の時間別予報がありません。モデルの時間別データが更新されると表示されます。');return}
 rows.forEach(r=>{
  const amount=hourlyPrecipitation(r),pop=forecastNumber(r,'precipitation_probability'),kind=hourlyWeatherKind(r);
  const card=node(host,'article','weather-hour weather-hour--'+kind);
  node(card,'b','weather-hour-time',rowHour(r));
  node(card,'span','weather-hour-icon',weatherGlyph(r.weather_code??r.weatherCode,r.symbol||r.weather,amount,pop,kind));
  node(card,'strong','weather-hour-temp',n(r.temperature_2m,0)+'°');
  node(card,'span','weather-hour-pop','降水 '+n(pop,0)+'%');
  node(card,'small','weather-hour-amount','雨量 '+n(amount,1)+' mm');
  if(amount>=0.05)node(card,'span','weather-hour-rainflag','雨予想');
  else if(Number.isFinite(pop)&&pop>=50)node(card,'span','weather-hour-rainflag weather-hour-rainflag--chance','雨の可能性');
  card.setAttribute('aria-label',rowHour(r)+'、'+conditionName(kind)+'、気温'+n(r.temperature_2m,0)+'度、降水確率'+n(pop,0)+'パーセント、雨量'+n(amount,1)+'ミリ');
 });
}
function renderDaily(){
 const host=$('weatherDaily');host.replaceChildren();
 const days=dailyRows();
 if(!days.length){node(host,'div','weather-empty','週間予報を取得できません。');return}
 if(!days.some(row=>row.date===selectedForecastDate))selectedForecastDate=days.find(row=>row.date===jstToday())?.date||days[0].date;
 days.forEach((row,index)=>{
  const info=dailyWeatherInfo(row);
  const button=node(host,'button','weather-day'+(row.date===selectedForecastDate?' is-selected':'')+(info.kind==='rain'?' is-rainy':''),'');
  button.type='button';button.dataset.weatherDate=row.date;
  button.setAttribute('aria-pressed',String(row.date===selectedForecastDate));
  node(button,'b','weather-day-name',index===0&&row.date===jstToday()?'今日':day(row.date));
  const flow=node(button,'span','weather-day-icon');renderWeatherFlow(flow,row,info,'weather-weather-flow--daily');
  node(button,'span','weather-day-desc',info.label);
  node(button,'strong','weather-day-high','↑ '+n(row.temperature_2m_max,0)+'°');
  node(button,'strong','weather-day-low','↓ '+n(row.temperature_2m_min,0)+'°');
  node(button,'small','weather-day-pop','降水\n'+n(info.pop,0)+'%');
  node(button,'small','weather-day-rain','雨量\n'+n(info.rainTotal,1)+' mm');
  host.appendChild(button);
 });
 host.querySelectorAll('button[data-weather-date]').forEach(button=>button.addEventListener('click',()=>{
  selectedForecastDate=button.dataset.weatherDate;selectedRainHour='';
  renderDaily();renderNow();renderDataQuality();renderHourly();renderMetricGraph();renderModels();
 }));
}
function svgEl(name,attrs,parent){
 const el=document.createElementNS('http://www.w3.org/2000/svg',name);
 Object.entries(attrs||{}).forEach(([key,value])=>el.setAttribute(key,String(value)));
 if(parent)parent.appendChild(el);return el;
}
function renderMetricGraph(){
 const host=$('weatherMetricGraph'),summary=$('weatherMetricSummary');
 if(!host||!summary)return;
 host.replaceChildren();summary.replaceChildren();
 const rows=selectedHourlyRows(),metric=METRICS[selectedMetric]||METRICS.temperature;
 const plotted=rows.map((row,index)=>({row,index,value:row[metric.key]===null||row[metric.key]===undefined||row[metric.key]===''?NaN:Number(row[metric.key])}));
 const valid=plotted.filter(item=>Number.isFinite(item.value));
 if(!valid.length){
  node(host,'div','weather-empty','この日時の'+metric.label+'データはありません。別の日を選ぶか、次回の気象データ更新を確認してください。');
  node(summary,'span','weather-detail-note','欠測値は補間していません。');return;
 }
 const svg=svgEl('svg',{viewBox:'0 0 760 220',role:'img','aria-label':area+' '+day(selectedForecastDate)+' '+metric.summary},host);
 const left=46,right=730,top=20,bottom=164,height=bottom-top,width=right-left;
 const values=valid.map(item=>item.value);
 const windGusts=selectedMetric==='wind'?valid.map(item=>item.row.wind_gusts_10m).filter(value=>value!==null&&value!==undefined&&value!==''&&Number.isFinite(Number(value))).map(Number):[];
 let min=Math.min(...values),max=Math.max(...values);
 if(selectedMetric==='temperature'){min=Math.floor((min-2)/2)*2;max=Math.ceil((max+2)/2)*2}
 else if(selectedMetric==='precipitation'){min=0;max=Math.max(1,Math.ceil(max*1.15*2)/2)}
 else if(selectedMetric==='wind'){min=0;max=Math.max(5,Math.ceil(Math.max(max,...windGusts)*1.15/2)*2)}
 else{min=0;max=100}
 if(max<=min)max=min+1;
 const xAt=i=>left+(rows.length<=1?0:i/(rows.length-1))*width;
 const yAt=v=>bottom-(v-min)/(max-min)*height;
 const pathFor=key=>{
  let path='',open=false;
  rows.forEach((row,index)=>{
   const raw=row[key];
   const value=raw===null||raw===undefined||raw===''?NaN:Number(raw);
   if(!Number.isFinite(value)){open=false;return}
   path+=(open?'L':'M')+xAt(index).toFixed(1)+' '+yAt(value).toFixed(1)+' ';
   open=true;
  });
  return path.trim();
 };
 for(let tick=0;tick<=3;tick++){
  const y=top+height*tick/3;
  svgEl('line',{x1:left,y1:y,x2:right,y2:y,class:'weather-chart-gridline'},svg);
  const value=max-(max-min)*tick/3;
  const t=svgEl('text',{x:left-10,y:y+4,'text-anchor':'end',class:'weather-chart-axis'},svg);t.textContent=n(value,metric.digits);
 }
 if(selectedMetric==='precipitation'){
  const barWidth=Math.max(7,Math.min(24,width/Math.max(1,rows.length)*.56));
  valid.forEach(item=>{
   const x=xAt(item.index)-barWidth/2,y=yAt(item.value);
   svgEl('rect',{x,y,width:barWidth,height:Math.max(1,bottom-y),rx:4,class:'weather-chart-bar'},svg);
  });
 }else{
  svgEl('path',{d:pathFor(metric.key),fill:'none',class:'weather-chart-line'},svg);
  valid.forEach(item=>svgEl('circle',{cx:xAt(item.index),cy:yAt(item.value),r:3.5,class:'weather-chart-point'},svg));
  if(selectedMetric==='wind'&&windGusts.length){
   svgEl('path',{d:pathFor('wind_gusts_10m'),fill:'none',class:'weather-chart-gust'},svg);
  }
 }
 [0,Math.floor((rows.length-1)*.25),Math.floor((rows.length-1)*.5),Math.floor((rows.length-1)*.75),rows.length-1].filter((v,i,a)=>a.indexOf(v)===i).forEach(index=>{
  const t=svgEl('text',{x:xAt(index),y:195,'text-anchor':'middle',class:'weather-chart-axis'},svg);t.textContent=rowHour(rows[index]);
 });
 const stats=node(summary,'div','weather-detail-stats');
 if(selectedMetric==='precipitation'){
  const total=valid.reduce((sum,item)=>sum+Math.max(0,item.value),0);
  const maxPop=Math.max(-1,...valid.map(item=>Number(item.row.precipitation_probability)).filter(Number.isFinite));
  [['予想雨量合計',n(total,1)+' mm'],['時間最大',n(max,1)+' mm'],['最大降水確率',maxPop<0?'—':n(maxPop,0)+'%']].forEach(([k,v])=>{const box=node(stats,'div','weather-detail-stat');node(box,'span','',k);node(box,'b','',v)});
 }else if(selectedMetric==='wind'){
  const average=values.reduce((sum,value)=>sum+value,0)/values.length;
  [['平均風速',n(average,1)+' m/s'],['最大風速',n(Math.max(...values),1)+' m/s'],['最大瞬間風速',windGusts.length?n(Math.max(...windGusts),1)+' m/s':'—']].forEach(([k,v])=>{const box=node(stats,'div','weather-detail-stat');node(box,'span','',k);node(box,'b','',v)});
 }else if(selectedMetric==='humidity'){
  const average=values.reduce((sum,value)=>sum+value,0)/values.length;
  [['平均湿度',n(average,0)+'%'],['最高湿度',n(Math.max(...values),0)+'%'],['最低湿度',n(Math.min(...values),0)+'%']].forEach(([k,v])=>{const box=node(stats,'div','weather-detail-stat');node(box,'span','',k);node(box,'b','',v)});
 }else{
  [['予想最高',n(Math.max(...values),1)+'°C'],['予想最低',n(Math.min(...values),1)+'°C'],['予報コマ',valid.length+'時間']].forEach(([k,v])=>{const box=node(stats,'div','weather-detail-stat');node(box,'span','',k);node(box,'b','',v)});
 }
 const source=forecastModel();
 node(summary,'small','weather-detail-note',day(selectedForecastDate)+' · '+(source?.name||'時間別予報モデル')+' · 取得 '+stamp(source?.data?.checkedAt)+'。欠測時間は補間せず、空白のまま表示します。');
 document.querySelectorAll('[data-weather-metric]').forEach(button=>{
  const active=button.dataset.weatherMetric===selectedMetric;
  button.setAttribute('aria-pressed',String(active));
 });
}
function renderModels(){
 const host=$('weatherModelRows');host.replaceChildren();const entries=Object.entries(models());
 entries.forEach(([id,m])=>{
  const card=document.createElement('article');card.className='weather-model-card';
  const d=m.daily?.find(item=>item.date===selectedForecastDate)||m.daily?.[0]||{};
  const hours=(m.hourly||[]).filter(item=>rowDate(item)===selectedForecastDate);
  const hourlyRainValues=hours.map(hourlyPrecipitation).filter(value=>value!==null);
  const hourlyRain=hourlyRainValues.length?hourlyRainValues.reduce((sum,value)=>sum+Math.max(0,value),0):null;
  const dailyRain=d.precipitation_sum!==null&&d.precipitation_sum!==undefined&&d.precipitation_sum!==''&&Number.isFinite(Number(d.precipitation_sum))?Math.max(0,Number(d.precipitation_sum)):null;
  const knownRain=[hourlyRain,dailyRain].filter(value=>value!==null);
  const rain=knownRain.length?Math.max(...knownRain):null;
  const pop=d.precipitation_probability_max;
  const kind=hours.some(item=>hourlyWeatherKind(item)==='rain')?'rain':conditionKind(d.weather_code,'','',rain,pop);
  node(card,'b','weather-model-name',MODEL_LABELS[id]||m.modelName||id);
  const summary=node(card,'div','weather-model-summary');
  node(summary,'span','weather-model-icon',weatherGlyph(d.weather_code,'',rain,pop,kind));
  node(summary,'strong','weather-model-temp',n(d.temperature_2m_max,0)+'° / '+n(d.temperature_2m_min,0)+'°');
  node(summary,'span','weather-model-condition',conditionName(kind));
  node(card,'span','weather-model-range','降水 '+n(pop,0)+'% · 雨量 '+n(rain,1)+' mm');
  node(card,'small','weather-model-time',day(selectedForecastDate)+' · 取得 '+stamp(m.checkedAt));host.appendChild(card);
 });
 const met=region()?.sources?.met_no;
 if(met?.current){
  const rows=(met.hourly||[]).filter(item=>rowDate(item)===selectedForecastDate);
  const rainValues=rows.map(item=>item.precipitation).filter(value=>value!==null&&value!==undefined&&value!==''&&Number.isFinite(Number(value))).map(Number);
  const rain=rainValues.length?rainValues.reduce((sum,value)=>sum+Math.max(0,value),0):null;
  const popValues=rows.map(item=>item.precipitation_probability).filter(value=>value!==null&&value!==undefined&&value!==''&&Number.isFinite(Number(value))).map(Number);
  const pop=popValues.length?Math.max(...popValues):null;
  const kind=rows.some(item=>hourlyWeatherKind(item)==='rain')?'rain':conditionKind(null,'','',rain,pop);
  const card=document.createElement('article');card.className='weather-model-card weather-model-independent';
  node(card,'b','weather-model-name','MET Norway');
  const summary=node(card,'div','weather-model-summary');
  node(summary,'span','weather-model-icon',weatherGlyph(null,'',rain,pop,kind));
  node(summary,'strong','weather-model-temp',rows.length?n(rows.reduce((sum,item)=>sum+Number(item.temperature_2m||0),0)/rows.length,0)+'°':'—');
  node(summary,'span','weather-model-condition',rows.length?conditionName(kind):'選択日の予報なし');
  node(card,'span','weather-model-range',rows.length?'降水 '+n(pop,0)+'% · 雨量 '+n(rain,1)+' mm':'短時間予報の対象外');
  node(card,'small','weather-model-time','取得 '+stamp(met.checkedAt));host.appendChild(card);
 }
 if(!host.children.length)node(host,'div','weather-empty','数値予報モデルを取得できません。');
}

function renderDataQuality(){
 const sourcesHost=$('weatherQualitySources'),spreadHost=$('weatherModelSpread'),summaryHost=$('weatherQualitySummary');
 if(!sourcesHost||!spreadHost||!summaryHost)return;
 sourcesHost.replaceChildren();spreadHost.replaceChildren();
 const meta={
  jma:{name:'気象庁',role:'公式の地域予報・警報'},
  open_meteo:{name:'Open-Meteo',role:'JMA MSM・ECMWF・GFS・ICONのモデル配信'},
  met_no:{name:'MET Norway',role:'独立した国家気象機関の予報'},
  yahoo:{name:'Yahoo! JAPAN',role:'降水ナウキャスト専用'}
 };
 const core=PRIMARY_FORECAST_SOURCES.map(id=>providerFreshness(id));
 const freshCount=core.filter(item=>item.state==='fresh').length;
 const rainFresh=providerFreshness('yahoo');
 summaryHost.textContent=(freshCount===core.length&&rainFresh.state==='fresh'?'主要データの更新は正常':'データの更新状態を確認してください')+' · 予報 '+freshCount+'/'+core.length+'系統 · Yahoo降水 '+rainFresh.label;
 summaryHost.dataset.state=freshCount===core.length&&rainFresh.state==='fresh'?'fresh':'review';
 QUALITY_SOURCE_IDS.forEach(id=>{
  const p=provider(id),fresh=providerFreshness(id),item=meta[id];
  const card=node(sourcesHost,'article','weather-quality-source is-'+fresh.state);
  card.dataset.source=id;card.dataset.state=fresh.state;
  const top=node(card,'div','weather-quality-source-top');
  node(top,'b','',item.name);
  node(top,'span','weather-quality-state is-'+fresh.state,fresh.label);
  node(card,'small','weather-quality-role',item.role);
  if(fresh.ageMinutes!==null)node(card,'small','weather-quality-time','確認 '+stamp(p.checkedAt)+' JST · '+ageLabel(fresh.ageMinutes));
  else if(p.checkedAt)node(card,'small','weather-quality-time','最終確認 '+stamp(p.checkedAt)+' JST');
  else node(card,'small','weather-quality-time','確認時刻なし');
  if(p.sourceUpdatedAt&&p.sourceUpdatedAt!==p.checkedAt)node(card,'small','weather-quality-time','元データ '+stamp(p.sourceUpdatedAt)+' JST');
  if(id==='open_meteo'){
   const count=Object.values(region()?.sources?.open_meteo?.models||{}).filter(m=>m?.daily?.length||m?.hourly?.length||m?.current).length;
   node(card,'small','weather-quality-detail','数値予報モデル '+count+'/4 · 同一配信元');
  }
  if(id==='yahoo'){
   const rain=yahooRainSummary(region());
   if(rain.latest)node(card,'small','weather-quality-detail','最新実測 '+rainClock(rain.latest)+' · '+ageLabel(rain.ageMinutes));
  }
  if(p.message)node(card,'small','weather-quality-message',p.message);
 });
 const spread=modelRangeForDate(selectedForecastDate||jstToday());
 const heading=node(spreadHost,'div','weather-model-spread-heading');
 node(heading,'b','','選択日 '+day(spread.date)+' · '+spread.label);
 node(heading,'small','',spread.modelCount+'/4モデルの日別予報を比較');
 const grid=node(spreadHost,'div','weather-model-spread-grid');
 spread.ranges.forEach(item=>{
  const card=node(grid,'div','weather-model-spread-item');
  node(card,'span','',item.label);
  const value=item.count===0?'—':item.count===1?n(item.min,item.digits)+item.unit:n(item.min,item.digits)+'〜'+n(item.max,item.digits)+item.unit;
  node(card,'b','',value);
  node(card,'small','',item.count>1?'幅 '+n(item.spread,item.digits)+item.unit+' · '+item.count+'モデル':item.count===1?'1モデルのみ':'未取得');
 });
 node(spreadHost,'small','weather-model-spread-note','モデル間の幅は予報のばらつきです。的中確率や統計的な信頼度ではありません。Open-Meteoの4モデルは同じ配信元のモデル比較であり、独立した4社の予報ではありません。');
}
function renderSources(){
 const host=$('weatherSourceCards');host.replaceChildren();
 PROVIDERS.forEach(meta=>{
  const p=provider(meta.id),st=status(p.status),fresh=providerFreshness(meta.id),card=document.createElement('article');card.className='weather-source-card '+st[1]+' is-'+fresh.state;
  const top=document.createElement('div');top.className='weather-source-top';node(top,'b','',meta.name);node(top,'span','weather-status '+st[1],st[0]);card.appendChild(top);
  node(card,'small','weather-source-kind',meta.kind);node(card,'p','weather-source-role',meta.role);
  node(card,'small','weather-source-freshness is-'+fresh.state,fresh.label+(fresh.ageMinutes===null?'':' · '+ageLabel(fresh.ageMinutes)));
  if(p.checkedAt)node(card,'small','weather-source-meta','確認 '+stamp(p.checkedAt)+' JST');
  if(p.sourceUpdatedAt)node(card,'small','weather-source-meta','元データ '+stamp(p.sourceUpdatedAt)+' JST');
  if(p.message)node(card,'small','weather-source-message',p.message);
  const a=document.createElement('a');a.href=meta.url;a.target='_blank';a.rel='noopener noreferrer';a.textContent='情報源・API仕様 ↗';card.appendChild(a);host.appendChild(card);
 });
 $('weatherSourceNote').textContent='確認時刻と元データの時刻は分けて表示します。予報は観測実績ではなく、モデル間の幅は的中確率を示しません。Open-Meteoの4モデルは同一配信元のモデル比較です。Yahoo! JAPANは降水ナウキャスト専用です。未接続・契約が必要な情報源は代替取得したように表示しません。';
}
function render(){
 if(!region()){$('weatherLoadStatus').textContent='選択地点のデータなし';return}
 renderSummary();renderNationalOverview();renderAlerts();renderNow();renderYahooNowcast();renderRainIntelligence();renderDataQuality();renderHourly();renderDaily();renderMetricGraph();renderModels();renderSources();
 window.PGM_WEATHER_SELECTED_AREA=area;
}
async function load(force=false){
 if(busy&&promise)return promise;
 busy=true;$('weatherLoadStatus').textContent='取得中…';
 promise=(async()=>{
  try{
   const r=await fetch('./weather.json',{cache:force?'no-store':'no-cache'});
   if(!r.ok)throw Error('weather.json HTTP '+r.status);
   const next=await r.json();
   if(next.schemaVersion!==1||!Array.isArray(next.regions))throw Error('気象データ形式が不正です');
   data=next;window.PGM_WEATHER_DATA=next;
   if(!selectedForecastDate||!dailyRows().some(row=>row.date===selectedForecastDate))selectedForecastDate=jstToday();
   render();window.dispatchEvent(new CustomEvent('pgm:weather-updated'));$('weatherLoadStatus').textContent='取得済み';
   return next;
  }catch(error){
   $('weatherLoadStatus').textContent='取得エラー';
   if(!$('weatherSourceCards').children.length)$('weatherNow').textContent='気象データが未生成です。GitHub Actionsの気象データ取得処理を確認してください。';
   console.warn('[PGM weather]',error);return null;
  }finally{busy=false;promise=null}
 })();return promise;
}
function askWeather(){
 const q=area+'の現在の天気と今日・明日の予報を教えて。気象庁の公式予報・警報を優先し、Open-Meteoの数値予報モデルとMET Norwayのうち実際にAI利用可能な情報源を比較して。各情報源の更新時刻と予報対象時刻を分け、実測値と予報値も区別して。降水確率・降水量の見通しも説明し、情報源が利用できない場合は推測で補わず明示して。';
 if(typeof window.PGM_ASK_TEPCON==='function')window.PGM_ASK_TEPCON(q);
 else if(typeof window.PGM_OPEN_TEPCON_AI==='function')window.PGM_OPEN_TEPCON_AI();
}
window.PGM_WEATHER_RENDER=()=>load(false);
window.PGM_WEATHER_REFRESH=()=>load(true);
window.PGM_WEATHER_SELECTED_AREA=area;
function jstForecastWindowStart(){
 const parts=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Tokyo',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'}).formatToParts(new Date());
 const values={};parts.forEach(part=>{values[part.type]=part.value});
 return values.year+'-'+values.month+'-'+values.day+'T'+values.hour+':'+values.minute;
}
window.PGM_WEATHER_AI_CONTEXT=()=>{
 const r=region();if(!data||!r)return null;
 const sources=r.sources||{},jma=sources.jma||{},om=sources.open_meteo||{},met=sources.met_no||{};
 const forecastStart=jstForecastWindowStart();
 const safeRegion={area:r.area,city:r.city,sources:{}};
 safeRegion.sources.jma={status:jma.status,publishedAt:jma.publishedAt,daily:(Array.isArray(jma.daily)?jma.daily:[]).slice(0,7).map(x=>({date:x.date,weather:x.weather,pop:x.pop,temperature:x.temperature,minTemp:x.minTemp,maxTemp:x.maxTemp})),warning:jma.warning||jma.alert||null};
 const models={};
 Object.entries(om.models||{}).slice(0,4).forEach(([id,m])=>{
  const current=m.current||{};
  const next24=(Array.isArray(m.hourly)?m.hourly:[]).filter(x=>String(x.time||'')>=forecastStart).slice(0,24);
  models[id]={modelName:m.modelName,checkedAt:m.checkedAt,current:{
   temperature_2m:current.temperature_2m,apparent_temperature:current.apparent_temperature,relative_humidity_2m:current.relative_humidity_2m,
   precipitation:current.precipitation,rain:current.rain,weather_code:current.weather_code,wind_speed_10m:current.wind_speed_10m,
   cloud_cover:current.cloud_cover
  },hourly:next24.map(x=>({
   time:x.time,temperature_2m:x.temperature_2m,precipitation_probability:x.precipitation_probability,precipitation:x.precipitation,rain:x.rain,wind_speed_10m:x.wind_speed_10m,
   cloud_cover:x.cloud_cover,cloud_cover_low:x.cloud_cover_low,cloud_cover_mid:x.cloud_cover_mid,cloud_cover_high:x.cloud_cover_high,
   shortwave_radiation:x.shortwave_radiation,direct_radiation:x.direct_radiation,diffuse_radiation:x.diffuse_radiation,
   direct_normal_irradiance:x.direct_normal_irradiance,sunshine_duration:x.sunshine_duration,is_day:x.is_day
  })),daily:(Array.isArray(m.daily)?m.daily:[]).slice(0,7).map(x=>({
   date:x.date,temperature_2m_max:x.temperature_2m_max,temperature_2m_min:x.temperature_2m_min,precipitation_probability_max:x.precipitation_probability_max,precipitation_sum:x.precipitation_sum
  }))};
 });
 safeRegion.sources.open_meteo={status:om.status,models};
 safeRegion.sources.met_no={status:met.status,current:{
  temperature_2m:met.current&&met.current.temperature_2m,relative_humidity_2m:met.current&&met.current.relative_humidity_2m,
  precipitation:met.current&&met.current.precipitation,wind_speed_10m:met.current&&met.current.wind_speed_10m
 },hourly:(Array.isArray(met.hourly)?met.hourly:[]).filter(x=>String(x.time||'')>=forecastStart).slice(0,24).map(x=>({time:x.time,temperature_2m:x.temperature_2m,precipitation:x.precipitation}))};
 const allowed=['jma','open_meteo','met_no'];
 const providers=Object.fromEntries(Object.entries(data.providers||{}).filter(([id])=>allowed.includes(id)).map(([id,p])=>[id,{name:p.name,status:p.status,checkedAt:p.checkedAt,message:p.message,url:p.url}]));
 return {updatedAt:data.updatedAt,selectedArea:area,forecastWindowStart:forecastStart,forecastHours:24,timezone:'Asia/Tokyo',providers,regions:[safeRegion],notes:(data.notes||[]).slice(0,5)};
};

document.addEventListener('DOMContentLoaded',()=>{
 const sel=$('weatherArea');
 sel?.addEventListener('change',()=>{
  area=AREAS.includes(sel.value)?sel.value:'東京';selectedForecastDate=jstToday();selectedRainHour='';
  window.PGM_WEATHER_SELECTED_AREA=area;render();
 });
 $('weatherRefresh')?.addEventListener('click',()=>load(true));
 $('weatherAskAI')?.addEventListener('click',askWeather);
 // Capture phase keeps metric selection working even if a parent view refreshes.
 document.addEventListener('click',event=>{
  const button=event.target?.closest?.('#weatherMetricTabs button[data-weather-metric]');
  if(!button)return;
  const metric=button.dataset.weatherMetric;
  if(!METRICS[metric])return;
  selectedMetric=metric;
  document.querySelectorAll('#weatherMetricTabs button[data-weather-metric]').forEach(item=>item.setAttribute('aria-pressed',String(item===button)));
  renderMetricGraph();
 },true);

 // Weather forecasts refresh independently of the temporarily paused radar feature.
 load(false);
 setInterval(()=>{if(document.visibilityState!=='hidden')load(false)},300000);
 document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')load(false)});
});
})();