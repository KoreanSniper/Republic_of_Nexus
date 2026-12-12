"""공개된 실제 자료로 장식 프레임과 성장·수집 슬롯이 있는 게임 카드를 그린다."""

from io import BytesIO
import math
from PIL import Image,ImageDraw,ImageFilter,ImageOps
from util.profiles.configuration import ProfileError,asset_path
from util.profiles.typography import Typography


def rgb(value):
    """육자리 테마 색상을 RGB 튜플로 변환한다."""
    return tuple(int(value[index:index+2],16) for index in (1,3,5))


def blend(first,second,ratio):
    """광택과 음영을 위한 두 색상의 중간색을 반환한다."""
    return tuple(round(a*(1-ratio)+b*ratio) for a,b in zip(first,second))


def facet_box(draw,box,fill,outline,width=1,cut=10):
    """모서리를 깎은 장식 패널을 그린다."""
    x,y,right,bottom=box
    points=[(x+cut,y),(right-cut,y),(right,y+cut),(right,bottom-cut),(right-cut,bottom),(x+cut,bottom),(x,bottom-cut),(x,y+cut)]
    draw.polygon(points,fill=fill);draw.line([*points,points[0]],fill=outline,width=width,joint='curve')


def sparkle(draw,x,y,radius,color):
    """테두리와 슬롯에 작은 빛 장식을 그린다."""
    draw.polygon([(x,y-radius),(x+radius*.22,y-radius*.22),(x+radius,y),(x+radius*.22,y+radius*.22),
        (x,y+radius),(x-radius*.22,y+radius*.22),(x-radius,y),(x-radius*.22,y-radius*.22)],fill=color)


def crest(draw,x,y,size,color,typography):
    """보유 계급을 뜻하지 않는 넥서스 서비스 문장을 그린다."""
    draw.line([(x,y),(x+size,y),(x+size-3,y+size*.66),(x+size*.5,y+size),(x+3,y+size*.66),(x,y)],fill=color,width=2,joint='curve')
    inset=size*.13
    draw.line([(x+inset,y+inset),(x+size-inset,y+inset),(x+size-inset*1.3,y+size*.61),(x+size/2,y+size*.82),
        (x+inset*1.3,y+size*.61),(x+inset,y+inset)],fill=color,width=1)
    typography.text((x+size*.29,y+size*.14),'N',int(size*.48),color,weight=750)


def wreath(draw,cx,cy,radius,color):
    """아바타 좌우에 월계수 줄기와 잎을 대칭 배치한다."""
    for side in (-1,1):
        stem=[]
        for index in range(11):
            angle=math.radians(28+index*11);x=cx+side*math.sin(angle)*radius;y=cy+math.cos(angle)*radius
            stem.append((x,y));dx=side*(9+index*.35)
            draw.polygon([(x-2,y+3),(x+dx,y-1),(x+dx*1.15,y-9),(x+dx*.4,y-5.4)],fill=color)
        draw.line(stem,fill=color,width=2)


def panel_rows(typography,section,width):
    """라벨과 값의 굵기·폭을 측정해 패널 내부 행을 구성한다."""
    rows=[];label_width=min(120,int(width*.34))
    for entry in section['entries']:
        size=31 if entry['label']=='레벨' else 24
        lines=typography.wrap(entry['value'],size,width-46-label_width,3,weight=650)
        rows.append(dict(label=entry['label'],lines=lines,size=size,height=max(37,len(lines)*(size+6))+11))
    return rows,label_width


def layout(data,typography,config):
    """공개 정보만으로 세 칸 패널과 수집 영역의 높이를 정한다."""
    design=config.get('design',{});margin=40;gap=20;usable=1120
    bio=typography.wrap(data.get('bio',''),22,813,4) if data.get('bio') else []
    header=max(design.get('header_height',330),330,274+len(bio)*29+18)
    sections=[dict(title=section['title'],entries=list(section['entries'])) for section in data['sections']]
    collection=next((section for section in sections if section['title']=='소장 정보'),None)
    sections=[section for section in sections if section['title']!='소장 정보']
    xp_section='성장' if data.get('experience_kind')=='citizen' else '직업'
    if data.get('experience') and not any(section['title']==xp_section for section in sections):sections.append(dict(title=xp_section,entries=[]))
    ordered=[]
    for title in ('시민 정보','성장','직업','활동'):ordered.extend(section for section in sections if section['title']==title)
    ordered.extend(section for section in sections if section['title'] not in ('시민 정보','성장','직업','활동'))
    panels=[];y=header
    for offset in range(0,len(ordered),3):
        group=ordered[offset:offset+3];width=(usable-gap*(len(group)-1))//len(group);plans=[]
        for section in group:
            rows,label_width=panel_rows(typography,section,width);xp=data.get('experience') if section['title']==xp_section else None
            plans.append(dict(section=section,rows=rows,label_width=label_width,xp=xp,height=max(118,68+sum(row['height'] for row in rows)+(112 if xp else 0))))
        group_height=max(plan['height'] for plan in plans)
        for index,plan in enumerate(plans):
            plan.update(x=margin+index*(width+gap),y=y,width=width,height=group_height);panels.append(plan)
        y+=group_height+gap
    show_slots=data.get('collection_slots',bool(data.get('collectibles')));collection_plan=None
    if collection or show_slots:
        summary=[]
        for entry in (collection or {}).get('entries',[]):summary.extend(typography.wrap(entry['label']+'  '+entry['value'],19,usable-48,2))
        collection_height=58+len(summary)*27+(120 if show_slots else 12)
        collection_plan=dict(x=margin,y=y,width=usable,height=collection_height,summary=summary,slots=show_slots);y+=collection_height+gap
    minimum=design.get('minimum_height',700) if panels and collection_plan else header+66
    return dict(bio=bio,panels=panels,collection=collection_plan,height=max(minimum,y+66))


def backdrop(style,height,config):
    """배경 원화와 정보 영역의 명암을 함께 확보한다."""
    base=rgb(style['colors']['background']);accent=rgb(style['colors']['accent']);image=Image.new('RGB',(1200,height),base);draw=ImageDraw.Draw(image)
    for y in range(height):draw.line((0,y,1200,y),fill=blend(base,blend(base,accent,.11),y/max(1,height-1)))
    background=style['background']
    if background.get('mode')=='image':
        path=asset_path(background['image_path'])
        if path.stat().st_size>config['asset_max_bytes']:raise ProfileError('배경 이미지가 너무 큽니다.')
        with Image.open(path) as source:
            if source.width*source.height>config['asset_max_pixels']:raise ProfileError('배경 이미지 크기를 줄여주세요.')
            painting=ImageOps.fit(source.convert('RGB'),(1200,height),method=Image.Resampling.LANCZOS,centering=(.5,0))
            image=Image.blend(painting,image,config.get('design',{}).get('image_overlay',.18))
    elif background.get('mode')=='solid':image=Image.new('RGB',(1200,height),base)
    else:
        draw=ImageDraw.Draw(image)
        for index in range(46):sparkle(draw,35+(index*173)%1130,30+(index*67)%260,2+index%3,blend(accent,(255,255,255),.6))
    overlay=Image.new('RGBA',image.size);shade=ImageDraw.Draw(overlay)
    for y in range(height):shade.line((0,y,1200,y),fill=(*base,round(18+72*max(0,min(1,(y-240)/max(1,height-240))))))
    return Image.alpha_composite(image.convert('RGBA'),overlay)


def draw_avatar(image,avatar,accent,colors,config):
    """실제 아바타를 원형 마스크·광륜·월계수·리본으로 장식한다."""
    cx,cy=167,190;size=174;portrait=Image.new('RGB',(size,size),colors['card']);loaded=False
    if avatar:
        try:
            with Image.open(BytesIO(avatar)) as source:
                if source.width*source.height<=config['asset_max_pixels']:
                    portrait=ImageOps.fit(source.convert('RGB'),(size,size),method=Image.Resampling.LANCZOS);loaded=True
        except (OSError,ValueError,Image.DecompressionBombError):pass
    if not loaded:
        pd=ImageDraw.Draw(portrait);color=blend(colors['text'],colors['card'],.4)
        pd.ellipse((59,34,115,90),fill=color);pd.ellipse((28,102,146,211),fill=color)
    halo=Image.new('RGBA',image.size);ImageDraw.Draw(halo).ellipse((cx-96,cy-96,cx+96,cy+96),outline=(*accent,180),width=8)
    image.alpha_composite(halo.filter(ImageFilter.GaussianBlur(9)));draw=ImageDraw.Draw(image)
    wreath(draw,cx,cy,106,blend(accent,(235,232,255),.5))
    draw.ellipse((cx-94,cy-94,cx+94,cy+94),fill=colors['background'],outline=accent,width=3)
    draw.ellipse((cx-88,cy-88,cx+88,cy+88),outline=blend(accent,(255,255,255),.5),width=1)
    mask=Image.new('L',(size,size));ImageDraw.Draw(mask).ellipse((0,0,size-1,size-1),fill=255)
    image.paste(portrait,(cx-size//2,cy-size//2),mask)
    draw.polygon([(cx-105,cy+85),(cx-52,cy+89),(cx,cy+96),(cx+52,cy+89),(cx+105,cy+85),
        (cx+92,cy+105),(cx+51,cy+112),(cx,cy+118),(cx-51,cy+112),(cx-92,cy+105)],fill=blend(accent,(255,255,255),.2),outline=accent)
    sparkle(draw,cx+65,cy-69,10,(248,243,224))


def draw_progress(image,plan,typography,colors,design):
    """성장 패널 안에 실제 경험치와 비율·다음 목표를 표시한다."""
    xp=plan['xp'];ratio=min(1,max(0,xp['current']/max(1,xp['required'])))
    x=plan['x']+22;y=plan['y']+plan['height']-108;width=plan['width']-44
    draw=ImageDraw.Draw(image);color=rgb(design.get('experience_color','#BD83FF'))
    typography.text((x,y),f'XP  {xp["current"]:,} / {xp["required"]:,}',18,colors['text'],width-64,weight=650)
    typography.text((x+width-57,y),f'{round(ratio*100)}%',18,color,57,weight=700)
    draw.rounded_rectangle((x,y+31,x+width,y+49),radius=9,fill=blend(colors['card'],(0,0,0),.5),outline=blend(color,colors['card'],.45),width=1)
    if ratio:
        fill_width=max(3,int((width-4)*ratio));mask=Image.new('L',(fill_width,14));ImageDraw.Draw(mask).rounded_rectangle((0,0,fill_width-1,13),radius=6,fill=255)
        bar=Image.new('RGBA',(fill_width,14));bd=ImageDraw.Draw(bar)
        for index in range(fill_width):bd.line((index,0,index,14),fill=blend(blend(color,(92,34,180),.5),blend(color,(255,255,255),.45),index/max(1,fill_width-1)))
        image.paste(bar,(x+2,y+33),mask)
    label='최고 레벨 달성' if xp['capped'] else f'다음 레벨까지 {xp["next"]:,} XP'
    typography.text((x,y+60),label,17,blend(colors['text'],colors['card'],.28),width)


def draw_collection(image,plan,data,typography,colors):
    """소장 정보와 다섯 개 전시 슬롯을 역할 고유 색상으로 그린다."""
    x,y,width,height=(plan[key] for key in ('x','y','width','height'));draw=ImageDraw.Draw(image)
    facet_box(draw,(x,y,x+width,y+height),(*colors['card'],245),(*blend(colors['accent'],colors['card'],.45),255),cut=12)
    title=f'◇  대표 수집품 ({len(data["collectibles"])}/5)' if plan['slots'] else '◇  소장 정보'
    typography.text((x+22,y+13),title,23,colors['text'],width-44,weight=700);cursor=y+53
    for line in plan['summary']:typography.text((x+22,cursor),line,19,blend(colors['text'],colors['card'],.2),width-44);cursor+=27
    if not plan['slots']:return
    selected=data['collectibles'][:5];gap=14;slot_width=(width-44-4*gap)//5;slot_y=cursor+6
    for index in range(5):
        sx=x+22+index*(slot_width+gap);box=(sx,slot_y,sx+slot_width,slot_y+90);item=selected[index] if index<len(selected) else None
        if item:
            try:color=rgb(item['color'])
            except (ValueError,IndexError,TypeError):color=colors['accent']
            glow=Image.new('RGBA',image.size);facet_box(ImageDraw.Draw(glow),box,None,(*color,180),width=5,cut=10)
            image.alpha_composite(glow.filter(ImageFilter.GaussianBlur(6)))
            facet_box(draw,box,(*blend(colors['card'],color,.13),255),(*color,255),width=2,cut=9)
            sparkle(draw,sx+19,slot_y+20,7,color)
            if item.get('image') and not str(item['image']).startswith('https://'):
                try:
                    resource=asset_path(item['image'])
                    if resource.stat().st_size<=8388608:
                        with Image.open(resource) as icon:
                            if icon.width*icon.height<=16000000:
                                miniature=ImageOps.contain(icon.convert('RGBA'),(26,26),method=Image.Resampling.LANCZOS)
                                image.alpha_composite(miniature,(sx+7,slot_y+7))
                except (OSError,ValueError,Image.DecompressionBombError):pass
            typography.text((sx+34,slot_y+8),item['category'],13,blend(colors['text'],color,.4),slot_width-44,weight=600)
            for number,line in enumerate(typography.wrap(item['name'],21,slot_width-24,2,weight=700)):
                typography.text((sx+12,slot_y+32+number*26),line,21,colors['text'],slot_width-24,weight=700)
        else:
            # 빈 슬롯도 대표 수집품 공개가 켜진 경우에만 그린다.
            line=blend(colors['text'],colors['card'],.78);facet_box(draw,box,(*colors['background'],230),(*line,200),cut=9);center=sx+slot_width//2
            draw.ellipse((center-15,slot_y+23,center+15,slot_y+53),outline=line,width=1)
            draw.line((center-7,slot_y+38,center+7,slot_y+38),fill=line,width=2);draw.line((center,slot_y+31,center,slot_y+45),fill=line,width=2)
            typography.text((sx+12,slot_y+62),'전시 슬롯',13,line,slot_width-24)


def draw_frame(image,style,colors):
    """선택 재질에 맞는 이중 프레임과 코너 장식을 마무리한다."""
    height=image.height;draw=ImageDraw.Draw(image);mode=style['border'].get('mode','classic')
    color={'gold':(223,191,117),'metal':(180,194,219),'neon':colors['accent']}.get(mode,blend(colors['accent'],(215,213,239),.35))
    if mode=='neon':
        halo=Image.new('RGBA',image.size);ImageDraw.Draw(halo).rounded_rectangle((10,10,1190,height-10),radius=28,outline=(*color,190),width=6)
        image.alpha_composite(halo.filter(ImageFilter.GaussianBlur(8)))
    draw.rounded_rectangle((10,10,1190,height-10),radius=26,outline=color,width=2)
    draw.rounded_rectangle((17,17,1183,height-17),radius=21,outline=(*color,150),width=1)
    for cx,cy,dx,dy in ((22,22,1,1),(1178,22,-1,1),(22,height-22,1,-1),(1178,height-22,-1,-1)):
        draw.line([(cx+48*dx,cy),(cx+10*dx,cy),(cx,cy+10*dy),(cx,cy+48*dy)],fill=color,width=2)
        for offset in (16,28):sparkle(draw,cx+offset*dx,cy+offset*dy,4,color)


def render_profile(data,style,avatar,config):
    """공개된 실제 데이터만 사용해 고급 게임 프로필 PNG를 메모리에 만든다."""
    scratch=Image.new('RGBA',(1200,700));measure=Typography(config['fonts'],ImageDraw.Draw(scratch));plan=layout(data,measure,config)
    height=plan['height'];design=config.get('design',{});colors={key:rgb(value) for key,value in style['colors'].items()};accent=colors['accent'];text=colors['text']
    muted=blend(text,colors['card'],.25);image=backdrop(style,height,config);draw=ImageDraw.Draw(image);typo=Typography(config['fonts'],draw)
    crest(draw,43,37,43,accent,typo);typo.text((99,31),'NEXUS REPUBLIC',24,blend(text,accent,.2),700,weight=650)
    draw.line((101,69,236,69),fill=accent,width=1);typo.text((248,57),'CITIZEN PROFILE',14,muted,400,weight=500)
    draw_avatar(image,avatar,accent,colors,config);typo.text((302,132),data['nickname'],49,text,835,weight=750)
    if data.get('title'):
        title=typo.fit(data['title']['name'],22,653,weight=650);chip_width=min(702,int(typo.width(title,22,650))+46)
        facet_box(draw,(302,203,302+chip_width,242),(*blend(colors['background'],accent,.35),245),(*accent,255),cut=9)
        typo.text((320,207),title,22,blend(text,accent,.2),chip_width-34,weight=650)
    if plan['bio']:
        by=255;facet_box(draw,(302,by,1146,by+len(plan['bio'])*29+15),(*colors['background'],225),(*blend(accent,colors['background'],.7),240),cut=10)
        for number,line in enumerate(plan['bio']):typo.text((317,by+5+number*29),line,22,text,813)
    titles={'시민 정보':('⌂','시민 정보'),'성장':('▣','시민 성장'),'직업':('▣','직업 정보'),'활동':('▦','활동 정보'),'자산':('◆','자산 정보')}
    for panel in plan['panels']:
        x,y,width,h=(panel[key] for key in ('x','y','width','height'))
        facet_box(draw,(x+3,y+5,x+width+3,y+h+5),(0,0,0,160),(0,0,0,0),cut=13)
        facet_box(draw,(x,y,x+width,y+h),(*colors['card'],245),(*blend(accent,colors['card'],.36),255),cut=12)
        icon,title=titles.get(panel['section']['title'],('◇',panel['section']['title']));typo.text((x+20,y+12),icon+'  '+title,24,text,width-40,weight=700)
        draw.line((x+17,y+51,x+width-17,y+51),fill=(*blend(accent,colors['card'],.65),255),width=1);cursor=y+64
        for row in panel['rows']:
            typo.text((x+22,cursor+4),row['label'],18,muted,panel['label_width']-12,weight=500)
            for number,line in enumerate(row['lines']):typo.text((x+22+panel['label_width'],cursor+number*(row['size']+6)),line,row['size'],text,width-44-panel['label_width'],weight=650)
            cursor+=row['height']
        if panel['xp']:draw_progress(image,panel,typo,colors,design)
    if plan['collection']:draw_collection(image,plan['collection'],data,typo,colors)
    draw_frame(image,style,colors);footer=height-48
    if data.get('citizenship'):typo.text((49,footer),'▦  CITIZEN SINCE '+data['citizenship'],17,muted,580,weight=500)
    brand=typo.fit(data.get('brand','NEXUS'),19,495,weight=650);typo.text((1150-typo.width(brand,19,650),footer-1),brand,19,text,495,weight=650)
    mask=Image.new('L',image.size);ImageDraw.Draw(mask).rounded_rectangle((0,0,1199,height-1),radius=31,fill=255);image.putalpha(mask)
    if config['width']!=1200:image=image.resize((config['width'],math.ceil(height*config['width']/1200)),Image.Resampling.LANCZOS)
    output=BytesIO();image.save(output,format='PNG',optimize=True);return output.getvalue()
