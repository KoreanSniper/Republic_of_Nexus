"""동봉된 글꼴의 지원 문자를 확인하고 실제 폭으로 텍스트를 배치한다."""

from functools import lru_cache
import unicodedata

from fontTools.ttLib import TTFont
from PIL import ImageFont

from util.profiles.configuration import asset_path


@lru_cache(maxsize=12)
def font_coverage(path,version):
    """글꼴별 문자표만 보관하고 파일 핸들은 즉시 닫는다."""
    with TTFont(path,lazy=True) as font:
        return frozenset(font.getBestCmap() or {})


@lru_cache(maxsize=12)
def font_axes(path,version):
    """가변 글꼴의 축 범위를 읽어 굵기 지정에 사용한다."""
    with TTFont(path,lazy=True) as font:
        return tuple((axis.axisTag,axis.minValue,axis.defaultValue,axis.maxValue) for axis in font['fvar'].axes) if 'fvar' in font else ()


class Typography:
    """렌더 작업마다 독립된 글꼴 객체로 한국어와 기호를 혼합한다."""

    def __init__(self,paths,draw):
        """폰트 파일과 문자 지원 범위를 준비한다."""
        self.draw=draw;self.paths=[str(asset_path(path)) for path in paths];self.fonts={}
        self.maps=[font_coverage(path,asset_path(path).stat().st_mtime_ns) for path in self.paths]

    def font(self,index,size,weight=400):
        """요청 크기의 작업 전용 글꼴을 가져온다."""
        key=(index,size,weight)
        if key not in self.fonts:
            font=ImageFont.truetype(self.paths[index],size)
            axes=font_axes(self.paths[index],asset_path(self.paths[index]).stat().st_mtime_ns)
            if axes:font.set_variation_by_axes([max(low,min(high,weight)) if name=='wght' else default for name,low,default,high in axes])
            self.fonts[key]=font
        return self.fonts[key]

    def runs(self,value,size,weight=400):
        """문자별 대체 글꼴을 고르고 연속한 글꼴 사용을 묶는다."""
        runs=[]
        for char in str(value):
            if char in ('\ufe0f','\ufe0e','\u200d'):continue
            if unicodedata.category(char).startswith('C'):char=' '
            index=next((i for i,cmap in enumerate(self.maps) if ord(char) in cmap),None)
            if index is None:index=0;char='?'
            if runs and runs[-1][0]==index:runs[-1]=(index,runs[-1][1]+char)
            else:runs.append((index,char))
        return [(self.font(index,size,weight),text) for index,text in runs]

    def width(self,value,size,weight=400):
        """대체 글꼴이 적용된 실제 표시 폭을 계산한다."""
        return sum(self.draw.textlength(text,font=font) for font,text in self.runs(value,size,weight))

    def fit(self,value,size,width,weight=400):
        """영역을 넘는 문자열은 측정 후 말줄임한다."""
        value=str(value).replace('\n',' ')
        if self.width(value,size,weight)<=width:return value
        while value and self.width(value+'…',size,weight)>width:value=value[:-1]
        return value+'…'

    def wrap(self,value,size,width,limit,weight=400):
        """한글·공백·줄바꿈을 유지하며 지정 줄 수 안에 배치한다."""
        lines=[];line=''
        for char in str(value):
            if char=='\n' or self.width(line+char,size,weight)>width:
                lines.append(line);line='' if char=='\n' else char
                if len(lines)>limit:break
            else:line+=char
        if line or not lines:lines.append(line)
        if len(lines)>limit:lines=lines[:limit];lines[-1]=self.fit(lines[-1]+'…',size,width,weight)
        return lines

    def text(self,xy,value,size,color,width=None,weight=400):
        """각 글꼴의 기준선을 맞춰 문자열을 그린다."""
        x,y=xy;value=self.fit(value,size,width,weight) if width is not None else str(value)
        for font,text in self.runs(value,size,weight):
            self.draw.text((x,y+size),text,font=font,fill=color,anchor='ls')
            x+=self.draw.textlength(text,font=font)
