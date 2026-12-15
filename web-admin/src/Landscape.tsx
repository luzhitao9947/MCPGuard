import {memo, useId} from "react";

// Inline artwork keeps the control plane's three-file asset contract and self-only CSP.
export const Landscape = memo(function Landscape({night=false}: {night?:boolean}) {
  const prefix = useId().replaceAll(":","");
  const paint = (key:string) => "url(#" + prefix + key + ")";
  const ref = (key:string) => "#" + prefix + key;
  return <svg className={night ? "night-scroll" : "river-scroll"} aria-hidden="true" focusable="false"
    viewBox={night ? "870 0 450 245" : "0 0 1320 245"} preserveAspectRatio={night?"xMaxYMax slice":"none"}>
    <defs>
      <linearGradient id={prefix+"far"} x2="0" y2="1">
        <stop stopColor="#6b9a9c"/><stop offset=".85" stopColor="#e4e7d6"/>
      </linearGradient>
      <linearGradient id={prefix+"ridge"} x2=".35" y2="1">
        <stop stopColor="#28686b"/><stop offset=".28" stopColor="#397d79"/>
        <stop offset=".56" stopColor="#5e9f8d"/><stop offset=".92" stopColor="#dae1c8"/>
      </linearGradient>
      <linearGradient id={prefix+"front"} x2="0" y2="1">
        <stop stopColor="#16494c"/><stop offset=".62" stopColor="#247064"/><stop offset="1" stopColor="#65998a"/>
      </linearGradient>
      <linearGradient id={prefix+"fade"}>
        <stop stopColor="white" stopOpacity={night?1:0}/><stop offset=".23" stopColor="white" stopOpacity={night?1:.06}/>
        <stop offset=".36" stopColor="white" stopOpacity={night?1:.30}/>
        <stop offset=".51" stopColor="white"/>
      </linearGradient>
      <linearGradient id={prefix+"fog"} x2="0" y2="1">
        <stop stopColor="#f8f5e9" stopOpacity="0"/><stop offset=".6" stopColor="#f8f5e9" stopOpacity=".86"/>
        <stop offset="1" stopColor="#e4e7d3" stopOpacity=".1"/>
      </linearGradient>
      <mask id={prefix+"soft"}><rect width="1320" height="245" fill={paint("fade")}/></mask>
      <filter id={prefix+"ink"} colorInterpolationFilters="sRGB" x="-5%" y="-5%" width="110%" height="110%">
        <feTurbulence baseFrequency=".044 .085" numOctaves="3" result="grain" seed="7"/>
        <feDisplacementMap in="SourceGraphic" in2="grain" scale="8" xChannelSelector="R" yChannelSelector="G"/>
      </filter>
      <pattern id={prefix+"rock"} width="21" height="39" patternUnits="userSpaceOnUse" patternTransform="skewX(-25)">
        <path d="M2 7l2 18-1 9m3-19 2 12M14 0l1 11-3 5 1 17M19 24l-1 10" stroke="#ffe9a8" strokeWidth=".7" opacity=".4" fill="none"/>
      </pattern>
      <g id={prefix+"fir"} fill="currentColor">
        <path d="M-1 0L1-31 2-2H4L5 0Zm1-7-9-6 10 4 8-9-8 11Zm0-10-7-5 8 3 6-7-5 9Z"/>
        <path d="M-8-28l5-3 2-5 4 2 2 3 6 3-1 1h-17Zm-8 8 3-4 3 1 4-4 6 2 5-3 5 4 3 1 2 3-7-1-8 2-8-2Zm-4 9 5-5 3 2 3-4 7 3v3l-9 1-5-2Zm23-5 4-4 6 1 4 4-7-1Z"/>
      </g>
      <g id={prefix+"pinegrove"}>
        {[0,7,15,22,30,38,45,54,63,70,79].map((x,i)=><use key={i} href={ref("fir")}
          transform={"translate("+x+" "+(Math.sin(i*2)*2)+") scale("+(.25+(i*7%11)*.054)+")"}/>)}
      </g>
      <path id={prefix+"cliff"} d="M-131 156L-97 134-78 98-72 92-62 72-51 76-45 58-37 56-26 30-17 29-10 8-4 6 1 0 10 9 14 31 24 41 27 66 41 61 54 74 57 96 69 99 86 124 115 130 167 167Z"/>
      <g id={prefix+"crag"}>
        <use href={ref("cliff")} fill={paint("ridge")} stroke="#ad9a61" strokeWidth="1.2"/>
        <path fill="#104850" opacity=".49" d="M1 1l12 27 11 13 4 25-10 35 20-38 12 9 16 33 35 36H26L9 122l-8-21 11-66-7-10-3 34-14 15 5-42Z"/>
        <path fill="#b4c886" opacity=".52" d="M-77 106l28-31-5 25-28 37 16-29Zm38-41 16-28-5 25-17 39 6-26-15 29Zm27-34 8-20-6 32-22 49 7-31Z"/>
        <use href={ref("cliff")} fill={paint("rock")}/>
        <path d="M-115 146l35-35 24-38-3 23m17-24 17-36-4 31-14 28m34-78L-20 71l-19 38m60-67-6 47-9 18m30-39-9 34 15-12 3-23" stroke="#d8bf7a" strokeWidth="1.1" opacity=".84" fill="none"/>
      </g>
      <g id={prefix+"pagoda"} fill="currentColor">
        <path d="M-6 0v-9H6V0M-5-10v-8H5v8m-9-9v-7h8v7m-7-9v-6h6v6M0-46l1 10h-2Z"/>
        {[0,1,2,3].map(i=><path key={i} transform={"translate(0 "+(-9-i*8)+") scale("+(1-i*.11)+" 1)"}
          d="M-14-4q5 3 14-4 9 7 14 4l-4 4h-20Z" stroke="#bc9761" strokeWidth=".65"/>)}
        <path d="M-3-7h1v4h-1zm5 0h1v4H2zm-4-8h1v3h-1zm4 0h1v3H2z" fill="#ffe5a1"/>
      </g>
    </defs>
    <g mask={paint("soft")}>
      <circle cx="705" cy="68" r="29" fill="#c9563d" opacity=".86"/>
      <g filter={paint("ink")}>
        <path fill={paint("far")} opacity=".6" d="M150 161l146-37 45-40 27 10 29-18 15 7 31 39 58-31 26-31 17 2 11 13 20-24 20 19 19-13 31 40 51-7 12 24 72-66 24 8 25-38 26 26 18 5 36 17 19-24 24 20 22-10 31 13 68-37 70 53 84-49 115 50 11 127H136Z"/>
        <path fill={paint("far")} d="M195 206l104-34 72-41 18 5 27-6 20-21 14 4 14-12 37 30 21-10 24 17 35-54 12-2 15 19 18-7 26 26 47 5 35-25 20 13 66-54 20 32 16 3 19-11 33 52 149-65 74 25 65-62 24 18 39-41 71 62 81 6v138Z"/>
        <use href={ref("crag")} transform="translate(813 73) scale(.66 .8)" opacity=".72"/>
        <use href={ref("crag")} transform="translate(906 22) scale(.93 1.13)"/>
        <use href={ref("crag")} transform="translate(1007 66) scale(.71 .85)"/>
        <use href={ref("crag")} transform="translate(1272 37) scale(1.24 1.13)"/>
        <use href={ref("crag")} transform="translate(525 108) scale(.76 .76)" opacity=".73"/>
      </g>
      <path d="M165 80Q600 148 824 127T1320 81V232H165Z" fill={paint("fog")}/>
      <g stroke="#c4aa70" fill="none" opacity=".62">
        <path d="M453 173h230m-78 6h178m-135 7h105m-322 30h345m-41-16h72m119-26h298m-281 7h171m-331 39h442"/>
        <path d="M661 147h99m-42 5h57m98 21h25m-276 32h16m8-2h15m178-46h95M615 66h106m-47 4h85" strokeWidth=".65"/>
      </g>
      <g filter={paint("ink")}>
        <path fill={paint("front")} d="M673 201q58-9 102-24t53-8l14-9 22 3 23-19 23 5 12-27 16-12 28 13 26-5 37-32 34 41 31 4 32 36-28 13-117-4-97 20Z"/>
        <path fill="#69a590" d="M758 183l57-13 22 3 35-8 27 4 25-28 31-12-44 53-13 3-76-5Z"/>
        <path d="M756 186l51-9 21-9 29 3 30-19 13 4 36-43 26 10 19 1 44-35" fill="none" stroke="#d1b978" strokeWidth="1.6"/>
      </g>
      <g color="#174c48"><use href={ref("pinegrove")} transform="translate(836 169) scale(.78 .64)"/>
        <use href={ref("pinegrove")} transform="translate(944 125) scale(.5 .54)"/>
        <use href={ref("pagoda")} transform="translate(958 122) scale(.85)"/>
      </g>
      <path fill={paint("fog")} d="M611 136h734v101H600Z"/>
      <g color="#133f40" fill="#123c3d">
        <path d="M990 219q48-4 103-40l24-9 14-25 20 4 31-31 11 3 25-16 26 13 31-30 13 4 40-31v165Z" fill={paint("front")} filter={paint("ink")}/>
        <use href={ref("pinegrove")} transform="translate(1156 142) rotate(-16) scale(1 .95)"/>
        <use href={ref("pinegrove")} transform="translate(1246 118) rotate(-23) scale(1.22 1.17)"/>
        <path d="M1071 207q136-35 164-62t97-14v107H869Z" opacity=".54"/>
        <use href={ref("fir")} transform="translate(1272 174) rotate(-14) scale(1.9)"/>
        <use href={ref("fir")} transform="translate(1300 154) rotate(6) scale(1.56)"/>
        <path d="M603 193q22 5 45-2l-8 6h-30Z"/>
        <path d="M613 194q12-15 21-1Z" fill="#916438"/>
        <circle cx="637" cy="182" r="2.1"/><path d="M637 184l-3 9h6Zm-2 2 21 12-16-11Z"/>
      </g>
      <path d="M428 201q112-40 166-16l-37-19-14-15-35-3-10-12-111 6-25 70Z" fill="#49796d" filter={paint("ink")}/>
      <g stroke="#224743" strokeWidth="1.65" strokeLinecap="round" fill="none">
        <path d="M598 53q8-3 14 3 1-6 9-8m-34 21q6-1 9 3 2-4 7-5m26-29q6-1 11 4 1-5 8-7m81 49q5 1 7 4 3-3 8-4"/>
      </g>
    </g>
  </svg>;
});
