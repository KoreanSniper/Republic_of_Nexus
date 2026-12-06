import discord

def create_embed(title: str, description: str = None, color: discord.Color = discord.Color.blue()) -> discord.Embed:
    """
    Embed 객체를 생성한다.
    title: 제목
    description: 설명 (선택)
    color: 색상 (기본값: 파란색)
    """
    embed = discord.Embed(title=title, description=description, color=color)
    return embed