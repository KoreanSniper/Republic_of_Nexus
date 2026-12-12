"""흑백 아바타와 문구를 디스크 저장 없이 명언 이미지로 합성한다."""

from io import BytesIO
import unicodedata

import emoji
from PIL import Image,ImageDraw,ImageOps,UnidentifiedImageError

from util.profiles.typography import Typography

WIDTH,HEIGHT=1200,630
FONTS=('asset/profiles/fonts/NotoSansKR.ttf','asset/profiles/fonts/NotoEmoji.ttf','asset/profiles/fonts/NotoSansSymbols2.ttf')


def clusters(value):
    """결합 문자와 이모지 묶음이 줄 경계에서 잘리지 않도록 나눈다."""
    matches={item['match_start']:item for item in emoji.emoji_list(value)}
    result=[];index=0
    while index<len(value):
        match=matches.get(index)
        if match:
            result.append(match['emoji']);index=match['match_end'];continue
        char=value[index]
        if unicodedata.combining(char) and result:result[-1]+=char
        else:result.append(char)
        index+=1
    return result


class QuoteTypography(Typography):
    """기존 글꼴 선택과 측정을 재사용하면서 이모지 결합 문자를 보존한다."""

    def runs(self,value,size,weight=400):
        """한글·영어·기호와 이모지별 글꼴을 고르고 결합 순서를 유지한다."""
        result=[]
        for token in clusters(str(value)):
            base=[ord(char) for char in token if char not in ('\ufe0f','\ufe0e','\u200d')]
            candidates=range(len(self.maps))
            if emoji.is_emoji(token):candidates=(1,0,2)
            index=next((i for i in candidates if all(code in self.maps[i] for code in base)),None)
            if index is None:index=0;token=''.join(char if ord(char) in self.maps[0] else '□' for char in token)
            if result and result[-1][0]==index:result[-1]=(index,result[-1][1]+token)
            else:result.append((index,token))
        return [(self.font(index,size,weight),text) for index,text in result]


def wrap_quote(typography,tokens,size,width):
    """실제 글꼴 폭을 측정하여 단어와 이모지 단위로 본문을 줄바꿈한다."""
    lines=[];line=''
    for word in ''.join(tokens).split():
        candidate=(line+' '+word) if line else word
        if typography.width(candidate,size,500)<=width:
            line=candidate;continue
        if line:lines.append(line);line=''
        if typography.width(word,size,500)<=width:line=word;continue
        for token in clusters(word):
            if line and typography.width(line+token,size,500)>width:lines.append(line);line=token
            else:line+=token
    if line:lines.append(line.rstrip())
    return lines or ['']


def quote_layout(typography,message):
    """본문을 생략하지 않고 오른쪽 영역 안에 들어가는 가장 큰 글자 크기를 고른다."""
    tokens=clusters(message);best=None;low,high=8,76
    while low<=high:
        size=(low+high)//2;lines=wrap_quote(typography,tokens,size,568)
        height=len(lines)*(size+max(5,size//4))
        if height<=390:best=(size,lines,height);low=size+1
        else:high=size-1
    if best is None:raise ValueError('문구가 이미지 영역을 초과합니다. 조금 줄여주세요.')
    return best


def avatar_image(raw):
    """다운로드 이미지의 크기를 제한하고 실패하면 기본 아바타 도형을 그린다."""
    if raw:
        try:
            with Image.open(BytesIO(raw)) as source:
                if source.width*source.height>16000000:raise ValueError('아바타 크기 제한 초과')
                portrait=ImageOps.fit(ImageOps.exif_transpose(source).convert('RGB'),(630,630),method=Image.Resampling.LANCZOS)
            return ImageOps.grayscale(portrait).convert('RGB')
        except (OSError,ValueError,UnidentifiedImageError,Image.DecompressionBombError):pass
    portrait=Image.new('RGB',(630,630),(45,45,45));draw=ImageDraw.Draw(portrait)
    draw.ellipse((190,115,440,365),fill=(170,170,170));draw.ellipse((85,355,545,815),fill=(150,150,150))
    return portrait


def render_quote(message,nickname,username,avatar=None):
    """1200×630 흑백 명언 이미지를 BytesIO로 반환하며 파일을 만들지 않는다."""
    if not isinstance(message,str) or not message.strip() or len(message)>2000:raise ValueError('문구는 1~2000자로 입력해주세요.')
    message=' '.join(''.join(char for char in message if char in '\n\t' or not unicodedata.category(char).startswith('C') or char=='\u200d').split())
    if not message:raise ValueError('표시할 수 있는 문구를 입력해주세요.')
    image=Image.new('RGB',(WIDTH,HEIGHT),'black');image.paste(avatar_image(avatar),(0,0))
    alpha=[]
    for x in range(630):
        ratio=max(0,min(1,(x-245)/385));alpha.append(round(255*ratio*ratio*(3-2*ratio)))
    mask=Image.frombytes('L',(630,630),bytes(alpha)*630)
    image.paste(Image.new('RGB',(630,630),'black'),(0,0),mask)
    draw=ImageDraw.Draw(image);typography=QuoteTypography(FONTS,draw)
    size,lines,body_height=quote_layout(typography,message)
    x,width=580,568;line_height=size+max(5,size//4)
    top=(HEIGHT-(body_height+110))//2
    for index,line in enumerate(lines):
        offset=(width-typography.width(line,size,500))/2
        typography.text((x+offset,top+index*line_height),line,size,'white',weight=500)
    author=typography.fit('- '+str(nickname).replace('\n',' '),30,width,500)
    handle=typography.fit('@'+str(username).lstrip('@').replace('\n',' '),21,width,400)
    y=top+body_height+26
    typography.text((x+(width-typography.width(author,30,500))/2,y),author,30,'white',weight=500)
    typography.text((x+(width-typography.width(handle,21))/2,y+42),handle,21,(145,145,145))
    watermark='@Nexus';typography.text((WIDTH-32-typography.width(watermark,19),HEIGHT-42),watermark,19,(115,115,115))
    output=BytesIO();image.save(output,format='PNG');output.seek(0)
    return output
