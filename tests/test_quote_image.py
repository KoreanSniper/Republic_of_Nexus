"""실제 사용자·서버 접속 없이 명언 이미지의 핵심 출력만 확인한다."""

from io import BytesIO
import unittest

from PIL import Image,ImageDraw

from util.quote_image import render_quote,quote_layout,QuoteTypography,FONTS,clusters
from cogs.quotes import Quotes


class QuoteTests(unittest.TestCase):
    """혼합 문자·자동 줄바꿈·흑백 합성·기본 아바타를 확인한다."""

    def test_image_dimensions_grayscale_and_command(self):
        """서로 다른 닉네임/사용자명을 받고 오른쪽 배경과 해상도를 유지한다."""
        avatar=BytesIO();Image.new('RGB',(160,160),(230,60,20)).save(avatar,'PNG')
        with render_quote('오늘의 한 걸음이 내일의 길이 된다. Hello, Nexus! ✨ 🌙','서버 닉네임','real_username',avatar.getvalue()) as output:
            with Image.open(output) as image:
                self.assertEqual(image.size,(1200,630))
                self.assertEqual(image.getpixel((1199,0)),(0,0,0))
                red,green,blue=image.getpixel((30,30));self.assertEqual((red,green),(green,blue))
        command=Quotes.quote
        self.assertEqual(command.name,'명언');self.assertEqual(command.parameters[0].display_name,'메시지')

    def test_long_text_and_missing_avatar(self):
        """긴 본문을 생략 없이 배치하고 아바타가 없거나 손상되어도 생성한다."""
        image=Image.new('RGB',(1200,630));typography=QuoteTypography(FONTS,ImageDraw.Draw(image))
        message=('꾸준함과 노력 🌟 Hello! ' * 80)[:1600]
        size,lines,height=quote_layout(typography,message)
        self.assertLessEqual(height,390);self.assertLess(size,76)
        self.assertEqual(''.join(lines).replace(' ',''),message.replace(' ',''))
        self.assertTrue(all(typography.width(line,size,500)<=568 for line in lines))
        self.assertIn('👨‍👩‍👧‍👦',clusters('가족 👨‍👩‍👧‍👦'))
        with render_quote('기본 이미지 테스트 ☕','닉네임','username',b'invalid') as output:
            self.assertTrue(output.getvalue().startswith(b'\x89PNG'))


if __name__=='__main__':
    unittest.main()
