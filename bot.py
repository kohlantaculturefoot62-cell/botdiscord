import os
import io
import json
import random
import asyncio
import datetime
import unicodedata
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from discord.ui import View, Select, Button

TOKEN = os.getenv("DISCORD_TOKEN")
ADMIN_LOG_CHANNEL_ID = int(os.getenv("ADMIN_LOG_CHANNEL_ID", 0))

# --- IDS DES CATÉGORIES ET RÔLES ---
CATEGORY_ROUGE_ID = 1541039212227465266  # Catégorie Sangaré
CATEGORY_JAUNE_ID = 1541039252064833547  # Catégorie Muntari
CATEGORY_REUNIFIE_ID = 1537440948697432064

CANDIDAT_ROLE_ID = 1535332671499280525    # Rôle @candidats

ELIMINE_ROLE_ID = 1535332789833171087     # Rôle @éliminés (anciens candidats)
SPECTATEUR_ROLE_ID = 1535332731221967059  # Rôle @spectateurs

# Rôle @orga : mets son ID ici, ou dans la variable d'environnement ORGA_ROLE_ID.
# Si l'ID vaut 0, le bot cherche un rôle dont le nom contient "orga" (orga, organisateur, organisation...).
ORGA_ROLE_ID = int(os.getenv("ORGA_ROLE_ID", 0))

TEAMS_CONFIG = {
    "Sangaré": {
        "color": discord.Color.red(),
        "category_id": CATEGORY_ROUGE_ID,
        "rooms": {
            "point-d-eau-rouge": 3,
            "foret-rouge": 3,
            "plage-rouge": 4,
            "riviere-rouge": 5
        }
    },
    "Muntari": {
        "color": discord.Color.gold(),
        "category_id": CATEGORY_JAUNE_ID,
        "rooms": {
            "point-d-eau-jaune": 3,
            "foret-jaune": 3,
            "plage-jaune": 4,
            "riviere-jaune": 5
        }
    },
    "Réunification": {
        "color": discord.Color.purple(),
        "category_id": CATEGORY_REUNIFIE_ID,  # Si 0, réutilise la catégorie où la commande /setup est lancée
        "rooms": {
            "plage-reunifiee": 6,
            "foret-reunifiee": 4,
            "point-d-eau-reunifie": 3,
            "riviere-reunifie": 8
        }
    }
}

rooms_data = {}
dashboard_messages = {}

# Catégories (salons secrets) JAMAIS utilisées pour les citations du jeu "Qui a dit ça ?"
QUOTE_EXCLUDED_CATEGORY_IDS = {CATEGORY_ROUGE_ID, CATEGORY_JAUNE_ID, CATEGORY_REUNIFIE_ID}

# Fichier qui mémorise les phrases déjà utilisées (pour ne jamais les répéter)
USED_QUOTES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "used_quotes.json")


class KohLantaBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        self.add_view(InsideRoomView())

    async def on_ready(self):
        await restore_state_from_discord(self)

        try:
            synced = await self.tree.sync()
            print(f"✅ {len(synced)} commandes slash synchronisées.")
        except Exception as e:
            print(f"❌ Erreur synchronisation commandes : {e}")

        for team_name in TEAMS_CONFIG.keys():
            self.add_view(DashboardView(team_name))

        print(f"🤖 Bot connecté et prêt : {self.user}")

bot = KohLantaBot()


# ==========================================
# 🛠️ GESTION DU RECOUVREMENT / FAIL-SAFE
# ==========================================

async def restore_state_from_discord(bot_instance):
    """Scanne uniquement les catégories définies pour reconstruire rooms_data proprement."""
    global rooms_data
    rooms_data.clear()

    for guild in bot_instance.guilds:
        for team_name, config in TEAMS_CONFIG.items():
            cat_id = config["category_id"]
            if not cat_id:
                continue

            category = guild.get_channel(cat_id)
            if not category or not isinstance(category, discord.CategoryChannel):
                continue

            for room_name, capacity in config["rooms"].items():
                channel = discord.utils.get(category.text_channels, name=room_name)
                if not channel:
                    continue

                occupants = []
                for target, overwrite in channel.overwrites.items():
                    if isinstance(target, discord.Member) and not target.bot:
                        if overwrite.read_messages is True:
                            occupants.append(target.id)

                rooms_data[channel.id] = {
                    "name": room_name,
                    "team": team_name,
                    "capacity": capacity,
                    "members": occupants
                }

    print(f"🔄 [Fail-Safe] État restauré : {len(rooms_data)} salons indexés.")


# ==========================================
# 📁 LOGS & CONTRÔLE DES SALONS
# ==========================================

async def archive_and_purge(channel, guild, reason_text):
    """Archive les messages vers le salon admin et purge."""
    admin_channel = guild.get_channel(ADMIN_LOG_CHANNEL_ID)
    messages = [msg async for msg in channel.history(limit=200, oldest_first=True)]
    user_messages = [msg for msg in messages if not msg.author.bot]

    if user_messages and admin_channel:
        log_text = f"=== ARCHIVE : {channel.name} ===\nÉvénement : {reason_text}\n\n"
        for msg in user_messages:
            log_text += f"[{msg.created_at.strftime('%H:%M:%S')}] {msg.author.name} : {msg.content}\n"

        file = discord.File(
            fp=io.BytesIO(log_text.encode('utf-8')),
            filename=f"log_{channel.name}.txt"
        )
        await admin_channel.send(content=f"📁 **Archive de {channel.mention}** (`{reason_text}`)", file=file)

    await channel.purge(limit=200)


async def send_room_control_panel(channel, guild):
    """Envoie le message d'accueil et le bouton de sortie dans le salon secret."""
    room_data = rooms_data.get(channel.id)
    if not room_data:
        return

    members_mentions = [guild.get_member(m_id).mention for m_id in room_data["members"] if guild.get_member(m_id)]
    occupants_str = ", ".join(members_mentions) if members_mentions else "Personne"

    embed = discord.Embed(
        title=f"📍 Lieu : {room_data['name'].replace('-rouge', '').replace('-jaune', '').replace('-reunifiee', '').replace('-reunifie', '').capitalize()}",
        description=(
            f"**Camp/Équipe :** {room_data['team']}\n"
            f"**Présents :** {occupants_str}\n"
            f"**Capacité :** {len(room_data['members'])}/{room_data['capacity']}\n\n"
            "💬 Les messages sont effacés et archivés dès qu'un membre entre ou sort.\n"
            "Pour partir : cliquez sur le bouton ci-dessous ou tapez `/quitter`."
        ),
        color=TEAMS_CONFIG[room_data['team']]['color']
    )
    await channel.send(embed=embed, view=InsideRoomView())


def generate_dashboard_embed(guild, team_name):
    """Génère l'embed pour le camp/l'équipe sélectionnée."""
    team_info = TEAMS_CONFIG[team_name]
    embed = discord.Embed(
        title=f"🗺️ Lieux de Rencontre — {team_name}",
        description=(
            "Sélectionnez un lieu ci-dessous pour vous y déplacer.\n"
            "Si vous êtes déjà dans un salon, vous changerez automatiquement de pièce.\n"
            "⚠️ *L'historique est purgé et envoyé aux admins à chaque mouvement.*"
        ),
        color=team_info["color"]
    )

    for ch_id, data in rooms_data.items():
        if data["team"] == team_name:
            channel = guild.get_channel(ch_id)
            if channel:
                members_mentions = [guild.get_member(m_id).mention for m_id in data["members"] if guild.get_member(m_id)]
                occupants_str = "\n".join(members_mentions) if members_mentions else "*Personne sur place*"
                status_icon = "🔴" if len(data["members"]) >= data["capacity"] else "🟢"
                clean_name = data['name'].replace('-rouge', '').replace('-jaune', '').replace('-reunifiee', '').replace('-reunifie', '').capitalize()

                embed.add_field(
                    name=f"{status_icon} {clean_name} ({len(data['members'])}/{data['capacity']})",
                    value=occupants_str,
                    inline=True
                )
    return embed


async def refresh_dashboard_team(guild, team_name):
    """Met à jour le tableau de bord d'une équipe ou du camp réunifié."""
    message = dashboard_messages.get(team_name)
    if message:
        try:
            await message.edit(
                embed=generate_dashboard_embed(guild, team_name),
                view=DashboardView(team_name)
            )
        except Exception as e:
            print(f"Erreur actualisation dashboard {team_name} : {e}")


async def user_leaves_room(user, guild):
    """Fait sortir un membre de son salon actuel."""
    current_ch_id = None
    for ch_id, data in rooms_data.items():
        if user.id in data["members"]:
            current_ch_id = ch_id
            break

    if not current_ch_id:
        for ch_id, data in rooms_data.items():
            ch = guild.get_channel(ch_id)
            if ch and ch.overwrites_for(user).read_messages is True:
                current_ch_id = ch_id
                break

    if not current_ch_id:
        return False, "Vous n'êtes dans aucun lieu."

    channel = guild.get_channel(current_ch_id)
    room = rooms_data[current_ch_id]

    if channel:
        await archive_and_purge(channel, guild, f"{user.name} a QUITTÉ {room['name']}")
        await channel.set_permissions(user, overwrite=None)

    if user.id in room["members"]:
        room["members"].remove(user.id)

    if channel and len(room["members"]) > 0:
        await send_room_control_panel(channel, guild)

    await refresh_dashboard_team(guild, room["team"])
    return True, f"Vous avez quitté {room['name']}."


# ==========================================
# 🎛️ VUES ET INTERFACES (PERSISTANTES)
# ==========================================

class InsideRoomView(View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🚪 Quitter cet endroit", style=discord.ButtonStyle.danger, custom_id="btn_leave_inside_persistent")
    async def leave_inside_callback(self, interaction: discord.Interaction, button: Button):
        await interaction.response.defer(ephemeral=True)
        success, msg = await user_leaves_room(interaction.user, interaction.guild)
        await interaction.followup.send("✅ Vous êtes sorti du lieu." if success else f"ℹ️ {msg}", ephemeral=True)


class DashboardView(View):
    def __init__(self, team_name):
        super().__init__(timeout=None)
        self.team_name = team_name

        options = []
        for ch_id, data in rooms_data.items():
            if data["team"] == team_name:
                nb = len(data["members"])
                cap = data["capacity"]
                clean_name = data['name'].replace('-rouge', '').replace('-jaune', '').replace('-reunifiee', '').replace('-reunifie', '').capitalize()

                options.append(discord.SelectOption(
                    label=f"{clean_name} ({nb}/{cap})",
                    value=str(ch_id),
                    description="Complet !" if nb >= cap else f"Rejoindre ({cap - nb} place(s) restante(s))",
                    emoji="🔴" if nb >= cap else "🟢"
                ))

        if not options:
            options.append(discord.SelectOption(
                label="Aucun salon configuré",
                value="none",
                description="Lancez /setup d'abord"
            ))

        select = Select(
            placeholder=f"📍 Lieux disponibles ({team_name})...",
            options=options,
            custom_id=f"select_team_{team_name.lower()}"
        )
        select.callback = self.join_room_callback
        self.add_item(select)

    async def join_room_callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        if interaction.data["values"][0] == "none":
            await interaction.followup.send("❌ Aucun lieu disponible.", ephemeral=True)
            return

        user = interaction.user
        guild = interaction.guild
        target_channel_id = int(interaction.data["values"][0])

        if target_channel_id not in rooms_data:
            await interaction.followup.send("❌ Salon introuvable.", ephemeral=True)
            return

        target_room = rooms_data[target_channel_id]
        target_channel = guild.get_channel(target_channel_id)

        # 1. Vérification du rôle @Candidat pour tous
        candidat_role = guild.get_role(CANDIDAT_ROLE_ID)
        if candidat_role and candidat_role not in user.roles:
            await interaction.followup.send("⛔ Seuls les membres ayant le rôle **Candidat** peuvent rejoindre ces lieux.", ephemeral=True)
            return

        # 2. Vérification du rôle d'équipe (sauf pour la réunification où seule l'appartenance au rôle candidat suffit)
        if target_room["team"] != "Réunification":
            user_roles_names = [role.name for role in user.roles]
            if target_room["team"] not in user_roles_names:
                await interaction.followup.send(f"⛔ Vous devez avoir le rôle **{target_room['team']}** pour utiliser ceci !", ephemeral=True)
                return

        if user.id in target_room["members"]:
            await interaction.followup.send("ℹ️ Vous êtes déjà dans ce lieu.", ephemeral=True)
            return

        for ch_id, data in rooms_data.items():
            if user.id in data["members"]:
                await user_leaves_room(user, guild)
                break

        if len(target_room["members"]) >= target_room["capacity"]:
            await interaction.followup.send("⛔ Ce lieu a atteint sa capacité maximale.", ephemeral=True)
            return

        await archive_and_purge(target_channel, guild, f"{user.name} a REJOINT {target_room['name']}")

        target_room["members"].append(user.id)
        await target_channel.set_permissions(user, read_messages=True, send_messages=True, read_message_history=True)

        clean_name = target_room['name'].replace('-rouge', '').replace('-jaune', '').replace('-reunifiee', '').replace('-reunifie', '').capitalize()
        await interaction.followup.send(f"✅ Direction **{clean_name}** ! {target_channel.mention}", ephemeral=True)
        await send_room_control_panel(target_channel, guild)
        await refresh_dashboard_team(guild, target_room["team"])


# ==========================================
# ⚡ SLASH COMMANDS (/)
# ==========================================

async def setup_team_helper(interaction: discord.Interaction, team_name: str):
    """Crée ou réutilise les salons sans créer de doublons en mémoire."""
    global dashboard_messages, rooms_data
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    config = TEAMS_CONFIG[team_name]

    # Détermination de la catégorie cible
    cat_id = config["category_id"]
    category = guild.get_channel(cat_id) if cat_id else interaction.channel.category

    if not category or not isinstance(category, discord.CategoryChannel):
        await interaction.followup.send(f"❌ Impossible de trouver la catégorie pour {team_name}. Lancez la commande directement dans la catégorie voulue ou configurez un ID valide !", ephemeral=True)
        return

    TEAMS_CONFIG[team_name]["category_id"] = category.id

    # Nettoyage des anciens salons en mémoire pour ce camp
    to_delete = [ch_id for ch_id, d in rooms_data.items() if d["team"] == team_name]
    for ch_id in to_delete:
        del rooms_data[ch_id]

    candidat_role = guild.get_role(CANDIDAT_ROLE_ID)
    team_role = discord.utils.get(guild.roles, name=team_name)

    for channel_name, capacity in config["rooms"].items():
        channel = discord.utils.get(category.text_channels, name=channel_name)
        if not channel:
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(read_messages=False),
                guild.me: discord.PermissionOverwrite(read_messages=True, send_messages=True)
            }
            if candidat_role:
                overwrites[candidat_role] = discord.PermissionOverwrite(read_messages=False)
            if team_role:
                overwrites[team_role] = discord.PermissionOverwrite(read_messages=False)

            channel = await guild.create_text_channel(name=channel_name, category=category, overwrites=overwrites)

        occupants = [
            target.id for target, ow in channel.overwrites.items()
            if isinstance(target, discord.Member) and not target.bot and ow.read_messages is True
        ]

        rooms_data[channel.id] = {
            "name": channel_name,
            "team": team_name,
            "capacity": capacity,
            "members": occupants
        }

    embed = generate_dashboard_embed(guild, team_name)
    view = DashboardView(team_name)
    msg = await interaction.channel.send(embed=embed, view=view)
    dashboard_messages[team_name] = msg
    await interaction.followup.send(f"✅ Tableau de bord pour **{team_name}** initialisé !", ephemeral=True)


@bot.tree.command(name="setup_sangare", description="Crée le tableau de bord pour l'équipe Sangaré")
@app_commands.default_permissions(administrator=True)
async def slash_setup_sangare(interaction: discord.Interaction):
    await setup_team_helper(interaction, "Sangaré")


@bot.tree.command(name="setup_muntari", description="Crée le tableau de bord pour l'équipe Muntari")
@app_commands.default_permissions(administrator=True)
async def slash_setup_muntari(interaction: discord.Interaction):
    await setup_team_helper(interaction, "Muntari")


@bot.tree.command(name="setup_reunification", description="Crée le tableau de bord pour la Réunification")
@app_commands.default_permissions(administrator=True)
async def slash_setup_reunification(interaction: discord.Interaction):
    await setup_team_helper(interaction, "Réunification")


@bot.tree.command(name="quitter", description="Quitter votre salon secret actuel")
async def slash_quitter(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    success, msg = await user_leaves_room(interaction.user, interaction.guild)
    await interaction.followup.send("✅ Vous êtes sorti du lieu." if success else f"ℹ️ {msg}", ephemeral=True)


@bot.tree.command(name="synchro", description="Resynchronise manuellement les salons et les tableaux de bord")
@app_commands.default_permissions(administrator=True)
async def slash_synchro(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    await restore_state_from_discord(bot)
    for team_name in TEAMS_CONFIG.keys():
        await refresh_dashboard_team(interaction.guild, team_name)
    await interaction.followup.send("✅ Données et dashboards resynchronisés avec succès !", ephemeral=True)


@bot.tree.command(name="expulser", description="Expulse un joueur d'un lieu secret")
@app_commands.describe(membre="Le joueur à expulser du salon")
@app_commands.default_permissions(manage_messages=True)
async def slash_expulser(interaction: discord.Interaction, membre: discord.Member):
    await interaction.response.defer(ephemeral=True)

    found_channel = None
    found_room_name = None

    for ch_id, data in rooms_data.items():
        if membre.id in data["members"]:
            found_channel = interaction.guild.get_channel(ch_id)
            found_room_name = data["name"]
            break

    if not found_channel:
        for team_name, config in TEAMS_CONFIG.items():
            if not config["category_id"]:
                continue
            category = interaction.guild.get_channel(config["category_id"])
            if category and isinstance(category, discord.CategoryChannel):
                for ch in category.text_channels:
                    overwrites = ch.overwrites_for(membre)
                    if overwrites.read_messages is True:
                        found_channel = ch
                        found_room_name = ch.name
                        break
            if found_channel:
                break

    if not found_channel:
        await interaction.followup.send(f"❌ {membre.mention} n'a accès à aucun salon secret actuellement.", ephemeral=True)
        return

    clean_name = found_room_name.replace("-rouge", "").replace("-jaune", "").replace("-reunifiee", "").replace("-reunifie", "").capitalize()
    await archive_and_purge(found_channel, interaction.guild, f"{membre.name} a été EXPULSÉ de {clean_name}")
    await found_channel.set_permissions(membre, overwrite=None)

    if found_channel.id in rooms_data:
        if membre.id in rooms_data[found_channel.id]["members"]:
            rooms_data[found_channel.id]["members"].remove(membre.id)

        if len(rooms_data[found_channel.id]["members"]) > 0:
            await send_room_control_panel(found_channel, interaction.guild)

        await refresh_dashboard_team(interaction.guild, rooms_data[found_channel.id]["team"])

    await interaction.followup.send(f"👟 **{membre.display_name}** a été expulsé(e) du lieu **{clean_name}**.", ephemeral=True)

    try:
        await membre.send(f"⏳ Vous avez été retiré(e) du salon **{clean_name}** par l'arbitre.")
    except discord.Forbidden:
        pass


# ==========================================================
# 🎮 MINI-JEUX
# ==========================================================
# /jeux        : liste des jeux
# /totem       : devine le nombre secret (plus haut / plus bas)
# /qui_a_dit   : devine qui a écrit une phrase tirée de salons au hasard
# /qui_a_dit_spectateurs : idem, avec tous les salons visibles par les spectateurs
# /rapidite    : le premier à cliquer sur le bouton gagne
# /anagramme   : remets les lettres dans l'ordre
# /duel        : pierre-feuille-machette entre deux joueurs
# /reset_citations : (admin/orga) remet à zéro les phrases déjà utilisées
# --- Spécial foot (voir le bloc « JEUX DE FOOT » plus bas) ---
# /echelle, /echelle_preparer, /chiffres, /lettres, /pendu_foot, /qui_suis_je, /verifier_jeux
# ==========================================================

# Salons où une partie est déjà en cours (évite les parties qui se chevauchent)
parties_en_cours = set()


def normaliser(texte: str) -> str:
    """Minuscule, sans accents, sans espaces autour : pour comparer des mots."""
    texte = unicodedata.normalize("NFD", texte.strip().lower())
    return "".join(c for c in texte if unicodedata.category(c) != "Mn")


def format_scores(scores: dict) -> str:
    """Classement lisible à partir de {user_id: points}."""
    if not scores:
        return "*Personne n'a marqué de point.*"
    medailles = ["🥇", "🥈", "🥉"]
    classement = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    lignes = []
    for i, (uid, pts) in enumerate(classement):
        icone = medailles[i] if i < 3 else "▫️"
        lignes.append(f"{icone} <@{uid}> — **{pts}** pt(s)")
    return "\n".join(lignes)


async def reserver_salon(interaction: discord.Interaction) -> bool:
    """Réserve le salon pour une partie. Renvoie False (et répond) s'il est déjà pris."""
    if interaction.channel.id in parties_en_cours:
        await interaction.response.send_message("⛔ Une partie est déjà en cours dans ce salon !", ephemeral=True)
        return False
    parties_en_cours.add(interaction.channel.id)
    return True


@bot.tree.command(name="jeux", description="Affiche la liste des mini-jeux disponibles")
async def slash_jeux(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🎮 Mini-jeux du camp",
        description=(
            "🗿 `/totem` — Devine le nombre secret avant les autres\n"
            "🕵️ `/qui_a_dit` — Qui a dit cette phrase ? (citations tirées des salons)\n"
            "👁️ `/qui_a_dit_spectateurs` — Idem, mais avec les salons secrets (réservé aux spectateurs)\n"
            "⚡ `/rapidite` — Le plus rapide à cliquer gagne\n"
            "🔤 `/anagramme` — Remets les lettres dans l'ordre\n"
            "⚔️ `/duel` — Pierre-Feuille-Machette contre un autre joueur\n\n"
            "**⚽ Spécial foot**\n"
            "🔤 `/echelle` — Passe d'un joueur à un autre en changeant une lettre à la fois\n"
            "🔢 `/chiffres` — Le compte est bon : devine le record d'un joueur\n"
            "🔠 `/lettres` — Le mot le plus long avec 10 lettres tirées au sort\n"
            "🎩 `/pendu_foot` — Pendu : joueurs, clubs, stades, termes de foot\n"
            "❓ `/qui_suis_je` — Devine le joueur grâce aux indices"
        ),
        color=discord.Color.orange()
    )
    await interaction.response.send_message(embed=embed)


# ------------------------------------------
# 🗿 LE TOTEM MAUDIT
# ------------------------------------------

@bot.tree.command(name="totem", description="🗿 Le Totem Maudit : devinez le nombre secret avant les autres !")
@app_commands.describe(maximum="Le nombre secret est entre 1 et ce maximum (défaut : 100)")
async def slash_totem(interaction: discord.Interaction, maximum: app_commands.Range[int, 10, 1000] = 100):
    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    secret = random.randint(1, maximum)
    duree = 90
    essais = {}

    embed = discord.Embed(
        title="🗿 LE TOTEM MAUDIT",
        description=(
            f"Un nombre secret est caché entre **1 et {maximum}**.\n"
            "Tapez simplement un nombre dans le salon !\n"
            "Je vous dirai **plus haut** ⬆️ ou **plus bas** ⬇️.\n\n"
            f"⏳ Vous avez **{duree} secondes**. Le premier à trouver gagne l'immunité ! 🔥"
        ),
        color=discord.Color.dark_orange()
    )
    await interaction.response.send_message(embed=embed)

    loop = asyncio.get_running_loop()
    fin = loop.time() + duree
    gagnant = None

    def check(m):
        return m.channel.id == channel.id and not m.author.bot and m.content.strip().isdigit()

    try:
        while True:
            reste = fin - loop.time()
            if reste <= 0:
                break
            try:
                msg = await bot.wait_for("message", check=check, timeout=reste)
            except asyncio.TimeoutError:
                break

            guess = int(msg.content.strip())
            essais[msg.author.id] = essais.get(msg.author.id, 0) + 1

            if guess == secret:
                gagnant = msg.author
                break
            elif guess < secret:
                await msg.reply("⬆️ **Plus haut !**", mention_author=False)
            else:
                await msg.reply("⬇️ **Plus bas !**", mention_author=False)
    finally:
        parties_en_cours.discard(channel.id)

    if gagnant:
        result = discord.Embed(
            title="🏆 LE TOTEM EST TROUVÉ !",
            description=f"{gagnant.mention} a trouvé **{secret}** en **{essais[gagnant.id]}** essai(s) !\n🔥 Immunité (virtuelle) pour toi !",
            color=discord.Color.green()
        )
    else:
        result = discord.Embed(
            title="💀 Le totem reste maudit...",
            description=f"Personne n'a trouvé. Le nombre était **{secret}**.",
            color=discord.Color.dark_red()
        )
    await channel.send(embed=result)


# ------------------------------------------
# 🕵️ QUI A DIT ÇA ?
# ------------------------------------------

def load_used_quotes() -> set:
    try:
        with open(USED_QUOTES_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()


def save_used_quotes(used: set):
    try:
        with open(USED_QUOTES_FILE, "w", encoding="utf-8") as f:
            json.dump(list(used), f)
    except OSError as e:
        print(f"⚠️ Impossible de sauvegarder les citations utilisées : {e}")


used_quotes = load_used_quotes()


def is_valid_quote(msg: discord.Message, candidat_role) -> bool:
    """Une phrase est utilisable si elle vient d'un candidat, est lisible et jamais utilisée."""
    if msg.author.bot or msg.id in used_quotes:
        return False
    # L'auteur doit être (ou avoir été) candidat : rôle candidat OU rôle éliminé
    if not isinstance(msg.author, discord.Member):
        return False
    if not any(r.id in (CANDIDAT_ROLE_ID, ELIMINE_ROLE_ID) for r in msg.author.roles):
        return False
    text = msg.content.strip()
    if not (15 <= len(text) <= 250):
        return False
    if "http" in text.lower() or "@" in text or msg.mentions or msg.attachments:
        return False
    if text.startswith(("/", "!", "?", ".")):
        return False
    return True


def get_spectateur_role(guild):
    """Retrouve le rôle spectateurs."""
    return guild.get_role(SPECTATEUR_ROLE_ID)


def get_orga_role(guild):
    """Retrouve le rôle orga (par ID, sinon par nom contenant 'orga')."""
    if ORGA_ROLE_ID:
        return guild.get_role(ORGA_ROLE_ID)
    for role in guild.roles:
        if "orga" in normaliser(role.name):
            return role
    return None


def is_staff(member) -> bool:
    """Admin du serveur ou membre du rôle orga : peut tout lancer."""
    if member.guild_permissions.administrator:
        return True
    orga_role = get_orga_role(member.guild)
    return bool(orga_role and orga_role in member.roles)


def quote_channels(guild, candidat_role, only_channel=None, access_role=None):
    """Salons autorisés pour piocher une phrase.

    Mode normal (access_role=None) : jamais les salons secrets ni le salon admin,
    uniquement les salons visibles par les candidats.
    Mode spectateurs (access_role=rôle) : tous les salons que ce rôle peut voir
    (salons secrets inclus), et seulement ceux-là.
    """
    if only_channel:
        return [only_channel]
    result = []
    for ch in guild.text_channels:
        if access_role is None:
            if ch.category_id in QUOTE_EXCLUDED_CATEGORY_IDS or ch.id == ADMIN_LOG_CHANNEL_ID:
                continue
            # Uniquement les salons visibles par les candidats (évite de citer des salons privés/staff)
            if not ch.permissions_for(candidat_role).read_messages:
                continue
        else:
            # Uniquement les salons auxquels les spectateurs ont accès
            if not ch.permissions_for(access_role).read_messages:
                continue
        perms = ch.permissions_for(guild.me)
        if perms.read_messages and perms.read_message_history:
            result.append(ch)
    return result


async def pick_quote(guild, candidat_role, only_channel=None, access_role=None):
    """Choisit une phrase au hasard dans un salon au hasard, à une date au hasard."""
    channels = quote_channels(guild, candidat_role, only_channel, access_role)
    random.shuffle(channels)
    now = datetime.datetime.now(datetime.timezone.utc)

    for ch in channels[:25]:
        start = ch.created_at
        span = (now - start).total_seconds()
        # Plusieurs tentatives à des dates différentes dans le même salon
        for _ in range(3):
            random_date = start + datetime.timedelta(seconds=random.random() * span)
            try:
                batch = [m async for m in ch.history(limit=100, after=random_date)]
            except (discord.Forbidden, discord.HTTPException):
                break
            valid = [m for m in batch if is_valid_quote(m, candidat_role)]
            if valid:
                return random.choice(valid)
    return None


class QuiADitView(View):
    def __init__(self, options_members, voter_role_ids=None, placeholder="👤 Qui a dit ça ?"):
        super().__init__(timeout=None)
        self.votes = {}
        # si défini, seuls ces rôles (et les admins/orgas) peuvent voter
        self.voter_role_ids = voter_role_ids

        options = [
            discord.SelectOption(label=m.display_name[:100], value=str(m.id))
            for m in options_members
        ]
        self.select = Select(placeholder=placeholder, options=options)
        self.select.callback = self.on_vote
        self.add_item(self.select)

    async def on_vote(self, interaction: discord.Interaction):
        if self.voter_role_ids is not None:
            user = interaction.user
            autorise = is_staff(user) or any(r.id in self.voter_role_ids for r in user.roles)
            if not autorise:
                await interaction.response.send_message(
                    "⛔ Seuls les spectateurs, les orgas et les admins peuvent voter ici.", ephemeral=True
                )
                return
        self.votes[interaction.user.id] = int(interaction.data["values"][0])
        await interaction.response.send_message(
            "🗳️ Vote enregistré ! Tu peux le changer jusqu'à la fin du temps imparti.", ephemeral=True
        )


async def lancer_qui_a_dit(interaction: discord.Interaction, manches: int, temps: int, salon, spectateurs: bool):
    """Moteur commun de /qui_a_dit (normal) et /qui_a_dit_spectateurs (accès à tout ce que voient les spectateurs)."""
    guild = interaction.guild
    candidat_role = guild.get_role(CANDIDAT_ROLE_ID)
    if not candidat_role:
        await interaction.response.send_message("❌ Rôle candidat introuvable.", ephemeral=True)
        return

    spectateur_role = None
    if spectateurs:
        spectateur_role = get_spectateur_role(guild)
        if not spectateur_role:
            await interaction.response.send_message(
                "❌ Rôle spectateurs introuvable. Renseigne `SPECTATEUR_ROLE_ID` dans le code ou les variables d'environnement.",
                ephemeral=True
            )
            return
        # Réservé aux spectateurs, orgas et admins (le contenu des salons secrets ne doit pas fuiter vers les candidats)
        staff = is_staff(interaction.user)
        if not staff and spectateur_role not in interaction.user.roles:
            await interaction.response.send_message("⛔ Ce jeu est réservé aux **spectateurs**, orgas et admins.", ephemeral=True)
            return
        # Le jeu ne doit pas se lancer dans un salon lisible par les candidats (sauf pour les orgas/admins)
        if not staff and interaction.channel.permissions_for(candidat_role).read_messages:
            await interaction.response.send_message(
                "⛔ Lance ce jeu dans un salon que les candidats ne peuvent pas voir (salon des spectateurs).",
                ephemeral=True
            )
            return
        if salon and not salon.permissions_for(spectateur_role).read_messages:
            await interaction.response.send_message("⛔ Les spectateurs n'ont pas accès à ce salon.", ephemeral=True)
            return
    else:
        # Si un salon précis est demandé, il ne doit pas être secret
        if salon and (salon.category_id in QUOTE_EXCLUDED_CATEGORY_IDS or salon.id == ADMIN_LOG_CHANNEL_ID):
            await interaction.response.send_message("⛔ Ce salon ne peut pas être utilisé pour ce jeu.", ephemeral=True)
            return

    # Joueurs proposés comme réponses : candidats + éliminés (anciens candidats)
    elimine_role = guild.get_role(ELIMINE_ROLE_ID)
    candidats = {m.id: m for m in candidat_role.members if not m.bot}
    if elimine_role:
        candidats.update({m.id: m for m in elimine_role.members if not m.bot})
    candidats = list(candidats.values())
    if len(candidats) < 4:
        await interaction.response.send_message("❌ Pas assez de candidats pour jouer.", ephemeral=True)
        return

    if not await reserver_salon(interaction):
        return

    titre_jeu = "QUI A DIT ÇA ? (SPECTATEURS)" if spectateurs else "QUI A DIT ÇA ?"
    await interaction.response.send_message(
        f"🕵️ **{titre_jeu}** — {manches} manche(s), {temps}s pour voter à chaque fois.\n"
        "Je cherche des phrases dans les salons du serveur... 🔎"
    )

    channel = interaction.channel
    scores = {}
    manches_jouees = 0

    try:
        for numero in range(1, manches + 1):
            quote = await pick_quote(guild, candidat_role, salon, spectateur_role)
            if not quote:
                await channel.send("😕 Je n'ai plus de nouvelle phrase à te proposer pour l'instant.")
                break

            used_quotes.add(quote.id)
            save_used_quotes(used_quotes)

            auteur = quote.author
            autres = [m for m in candidats if m.id != auteur.id]
            choix = random.sample(autres, min(9, len(autres))) + [auteur]
            random.shuffle(choix)

            view = QuiADitView(choix, voter_role_ids={spectateur_role.id} if spectateur_role else None)
            embed = discord.Embed(
                title=f"🕵️ Manche {numero}/{manches} — Qui a dit ça ?",
                description=f"> {discord.utils.escape_mentions(quote.content.strip())}\n\n⏳ **{temps} secondes** pour voter !",
                color=discord.Color.blurple()
            )
            msg = await channel.send(embed=embed, view=view)
            await asyncio.sleep(temps)

            view.select.disabled = True
            try:
                await msg.edit(view=view)
            except discord.HTTPException:
                pass

            bons = [uid for uid, vote in view.votes.items() if vote == auteur.id]
            for uid in bons:
                scores[uid] = scores.get(uid, 0) + 1

            gagnants_txt = ", ".join(f"<@{uid}>" for uid in bons) if bons else "*Personne*"
            reveal = discord.Embed(
                title="🎭 Réponse",
                description=(
                    f"C'était **{auteur.display_name}** ({auteur.mention}) !\n"
                    f"📍 Dans {quote.channel.mention} — [voir le message]({quote.jump_url})\n\n"
                    f"✅ Bonne réponse : {gagnants_txt}"
                ),
                color=discord.Color.green() if bons else discord.Color.red()
            )
            await channel.send(embed=reveal)
            manches_jouees += 1
            await asyncio.sleep(3)
    finally:
        parties_en_cours.discard(channel.id)

    if manches_jouees:
        await channel.send(embed=discord.Embed(
            title="🏆 Classement final — Qui a dit ça ?",
            description=format_scores(scores),
            color=discord.Color.gold()
        ))


@bot.tree.command(name="qui_a_dit", description="🕵️ Devine qui a prononcé une phrase tirée des salons du serveur")
@app_commands.describe(
    manches="Nombre de phrases (défaut : 3)",
    temps="Secondes pour voter à chaque manche (défaut : 30)",
    salon="Piocher uniquement dans ce salon (optionnel)"
)
async def slash_qui_a_dit(
    interaction: discord.Interaction,
    manches: app_commands.Range[int, 1, 10] = 3,
    temps: app_commands.Range[int, 10, 120] = 30,
    salon: discord.TextChannel = None
):
    await lancer_qui_a_dit(interaction, manches, temps, salon, spectateurs=False)


@bot.tree.command(name="qui_a_dit_spectateurs", description="👁️ Qui a dit ça ? Version spectateurs : phrases de tous les salons que les spectateurs voient")
@app_commands.describe(
    manches="Nombre de phrases (défaut : 3)",
    temps="Secondes pour voter à chaque manche (défaut : 30)",
    salon="Piocher uniquement dans ce salon (optionnel)"
)
async def slash_qui_a_dit_spectateurs(
    interaction: discord.Interaction,
    manches: app_commands.Range[int, 1, 10] = 3,
    temps: app_commands.Range[int, 10, 120] = 30,
    salon: discord.TextChannel = None
):
    await lancer_qui_a_dit(interaction, manches, temps, salon, spectateurs=True)


@bot.tree.command(name="reset_citations", description="Remet à zéro la liste des phrases déjà utilisées dans /qui_a_dit")
async def slash_reset_citations(interaction: discord.Interaction):
    if not is_staff(interaction.user):
        await interaction.response.send_message("⛔ Réservé aux admins et aux orgas.", ephemeral=True)
        return
    used_quotes.clear()
    save_used_quotes(used_quotes)
    await interaction.response.send_message("♻️ Les phrases pourront de nouveau être tirées.", ephemeral=True)


# ------------------------------------------
# ⚡ ÉPREUVE DE RAPIDITÉ
# ------------------------------------------

class RapiditeView(View):
    def __init__(self):
        super().__init__(timeout=None)
        self.winner = None
        self.start = None
        self.event = asyncio.Event()
        self.elapsed = None

        self.btn = Button(label="⏳ Attends...", style=discord.ButtonStyle.secondary, disabled=True)
        self.btn.callback = self.on_click
        self.add_item(self.btn)

    async def on_click(self, interaction: discord.Interaction):
        if self.winner or self.start is None:
            await interaction.response.defer()
            return
        self.winner = interaction.user
        self.elapsed = asyncio.get_running_loop().time() - self.start
        self.btn.disabled = True
        self.btn.label = f"🏆 {interaction.user.display_name}"
        self.btn.style = discord.ButtonStyle.success
        await interaction.response.edit_message(view=self)
        self.event.set()


@bot.tree.command(name="rapidite", description="⚡ Épreuve de rapidité : le plus rapide à cliquer gagne !")
@app_commands.describe(manches="Nombre de manches (défaut : 3)")
async def slash_rapidite(interaction: discord.Interaction, manches: app_commands.Range[int, 1, 10] = 3):
    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    scores = {}
    await interaction.response.send_message(
        f"⚡ **ÉPREUVE DE RAPIDITÉ** — {manches} manche(s) ! Quand le bouton devient vert, cliquez le plus vite possible !"
    )

    try:
        for numero in range(1, manches + 1):
            await asyncio.sleep(2)
            view = RapiditeView()
            msg = await channel.send(f"🔥 **Manche {numero}/{manches}** — Préparez-vous...", view=view)

            await asyncio.sleep(random.uniform(3, 9))

            view.btn.disabled = False
            view.btn.label = "🔥 CLIQUE !"
            view.btn.style = discord.ButtonStyle.danger
            view.start = asyncio.get_running_loop().time()
            await msg.edit(content=f"🔥 **Manche {numero}/{manches}** — **GO !**", view=view)

            try:
                await asyncio.wait_for(view.event.wait(), timeout=15)
            except asyncio.TimeoutError:
                view.btn.disabled = True
                view.btn.label = "💤 Trop tard"
                await msg.edit(content=f"💤 **Manche {numero}/{manches}** — Personne n'a réagi.", view=view)
                continue

            scores[view.winner.id] = scores.get(view.winner.id, 0) + 1
            await msg.edit(
                content=f"🏆 **Manche {numero}/{manches}** — {view.winner.mention} gagne en **{int(view.elapsed * 1000)} ms** !"
            )
    finally:
        parties_en_cours.discard(channel.id)

    await channel.send(embed=discord.Embed(
        title="🏆 Classement — Rapidité",
        description=format_scores(scores),
        color=discord.Color.gold()
    ))


# ------------------------------------------
# 🔤 ANAGRAMME
# ------------------------------------------

MOTS_ANAGRAMME = [
    "machette", "collier", "immunite", "conseil", "aventurier", "bivouac", "radeau", "cocotier",
    "totem", "tribu", "idole", "epreuve", "reunification", "pirogue", "naufrage", "campement",
    "feu", "braises", "allumette", "poisson", "banane", "noix", "coco", "jungle", "plage", "foret",
    "riviere", "marmite", "hamac", "boussole", "carte", "oasis", "lagon", "rocher", "falaise",
    "strategie", "alliance", "trahison", "vote", "jury", "finale", "poteaux", "equilibre", "orientation",
    "survie", "faim", "soif", "moustique", "orage", "tempete", "cabane", "bambou", "liane", "sable",
    "recif", "mangrove", "volcan", "ananas", "cascade", "sentier", "tresor", "indice", "avantage",
]
mots_utilises = set()


def tirer_mot() -> str:
    global mots_utilises
    disponibles = [m for m in MOTS_ANAGRAMME if m not in mots_utilises]
    if not disponibles:
        mots_utilises = set()
        disponibles = list(MOTS_ANAGRAMME)
    mot = random.choice(disponibles)
    mots_utilises.add(mot)
    return mot


def melanger(mot: str) -> str:
    lettres = list(mot)
    for _ in range(20):
        random.shuffle(lettres)
        if "".join(lettres) != mot:
            break
    return "".join(lettres)


@bot.tree.command(name="anagramme", description="🔤 Remets les lettres dans l'ordre pour trouver le mot !")
@app_commands.describe(manches="Nombre de mots (défaut : 5)")
async def slash_anagramme(interaction: discord.Interaction, manches: app_commands.Range[int, 1, 15] = 5):
    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    scores = {}
    await interaction.response.send_message(
        f"🔤 **ANAGRAMME** — {manches} mot(s) à retrouver ! Écrivez la réponse directement dans le salon (20 secondes par mot)."
    )

    try:
        for numero in range(1, manches + 1):
            await asyncio.sleep(2)
            mot = tirer_mot()
            melange = melanger(mot)
            await channel.send(embed=discord.Embed(
                title=f"🔤 Mot {numero}/{manches}",
                description=f"# {' '.join(melange.upper())}\n*({len(mot)} lettres)*",
                color=discord.Color.teal()
            ))

            loop = asyncio.get_running_loop()
            fin = loop.time() + 20
            gagnant = None

            def check(m):
                return m.channel.id == channel.id and not m.author.bot and normaliser(m.content) == mot

            try:
                msg = await bot.wait_for("message", check=check, timeout=20)
                gagnant = msg.author
                await msg.add_reaction("✅")
            except asyncio.TimeoutError:
                pass

            if gagnant:
                scores[gagnant.id] = scores.get(gagnant.id, 0) + 1
                await channel.send(f"✅ {gagnant.mention} trouve **{mot.upper()}** !")
            else:
                await channel.send(f"⌛ Temps écoulé ! Le mot était **{mot.upper()}**.")
    finally:
        parties_en_cours.discard(channel.id)

    await channel.send(embed=discord.Embed(
        title="🏆 Classement — Anagramme",
        description=format_scores(scores),
        color=discord.Color.gold()
    ))


# ------------------------------------------
# ⚔️ DUEL : PIERRE - FEUILLE - MACHETTE
# ------------------------------------------

DUEL_EMOJIS = {"pierre": "🪨 Pierre", "feuille": "🍃 Feuille", "machette": "🔪 Machette"}
DUEL_BEATS = {"pierre": "machette", "machette": "feuille", "feuille": "pierre"}


class DuelView(View):
    def __init__(self, p1: discord.Member, p2: discord.Member):
        super().__init__(timeout=None)
        self.players = {p1.id: p1, p2.id: p2}
        self.choices = {}
        self.done = asyncio.Event()

    async def _choose(self, interaction: discord.Interaction, choice: str):
        uid = interaction.user.id
        if uid not in self.players:
            await interaction.response.send_message("⛔ Ce duel ne te concerne pas !", ephemeral=True)
            return
        if uid in self.choices:
            await interaction.response.send_message("ℹ️ Tu as déjà fait ton choix.", ephemeral=True)
            return
        self.choices[uid] = choice
        await interaction.response.send_message(f"✅ Tu as choisi **{DUEL_EMOJIS[choice]}**. En attente de l'adversaire...", ephemeral=True)
        if len(self.choices) == 2:
            self.done.set()

    @discord.ui.button(label="🪨 Pierre", style=discord.ButtonStyle.secondary)
    async def pierre(self, interaction: discord.Interaction, button: Button):
        await self._choose(interaction, "pierre")

    @discord.ui.button(label="🍃 Feuille", style=discord.ButtonStyle.success)
    async def feuille(self, interaction: discord.Interaction, button: Button):
        await self._choose(interaction, "feuille")

    @discord.ui.button(label="🔪 Machette", style=discord.ButtonStyle.danger)
    async def machette(self, interaction: discord.Interaction, button: Button):
        await self._choose(interaction, "machette")


@bot.tree.command(name="duel", description="⚔️ Défie un joueur à Pierre-Feuille-Machette")
@app_commands.describe(adversaire="Le joueur à défier")
async def slash_duel(interaction: discord.Interaction, adversaire: discord.Member):
    if adversaire.bot or adversaire.id == interaction.user.id:
        await interaction.response.send_message("❌ Choisis un autre joueur humain pour ton duel !", ephemeral=True)
        return

    p1, p2 = interaction.user, adversaire
    view = DuelView(p1, p2)
    await interaction.response.send_message(
        f"⚔️ **DUEL** : {p1.mention} VS {p2.mention}\nChoisissez votre arme en secret (60 secondes) !",
        view=view
    )
    msg = await interaction.original_response()

    try:
        await asyncio.wait_for(view.done.wait(), timeout=60)
    except asyncio.TimeoutError:
        for child in view.children:
            child.disabled = True
        await msg.edit(content="⌛ Duel annulé : tout le monde n'a pas joué à temps.", view=view)
        return

    for child in view.children:
        child.disabled = True

    c1, c2 = view.choices[p1.id], view.choices[p2.id]
    resume = f"{p1.mention} : **{DUEL_EMOJIS[c1]}**\n{p2.mention} : **{DUEL_EMOJIS[c2]}**\n\n"
    if c1 == c2:
        resume += "🤝 **Égalité !** Relancez un duel."
    elif DUEL_BEATS[c1] == c2:
        resume += f"🏆 **{p1.display_name}** remporte le duel !"
    else:
        resume += f"🏆 **{p2.display_name}** remporte le duel !"

    await msg.edit(content=f"⚔️ **DUEL TERMINÉ**\n{resume}", view=view)


# ==========================================================
# ⚽ JEUX DE FOOT
# ----------------------------------------------------------
# /echelle          : passer d'un joueur (ou d'un mot) à un autre en changeant UNE lettre à la fois
# /echelle_preparer : (orga) Gemini prépare et VÉRIFIE des échelles entre noms de joueurs
# /chiffres         : le compte est bon, avec un RECORD de joueur à deviner (le nombre est caché)
# /lettres          : le mot le plus long avec 10 lettres tirées au sort (mots validés par Gemini)
# /pendu_foot       : pendu avec des mots du monde du foot
# /qui_suis_je      : deviner un joueur grâce à des indices de plus en plus faciles
# /verifier_jeux    : (orga) Gemini contrôle les records et les indices
# ==========================================================

import ast
import re
import collections

# Gemini : même clé que celle déjà configurée dans les variables d'environnement
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
DOSSIER_BOT = os.path.dirname(os.path.abspath(__file__))
MOTS_FICHIER = os.path.join(DOSSIER_BOT, "mots_valides.json")        # mots déjà validés/refusés par Gemini (mémoire)
ECHELLE_FICHIER = os.path.join(DOSSIER_BOT, "echelle_defis.json")    # échelles entre joueurs vérifiées


async def gemini_json(prompt: str, temperature: float = 0.3):
    """Appelle Gemini et renvoie le JSON décodé."""
    if not GEMINI_API_KEY:
        raise RuntimeError("La variable d'environnement GEMINI_API_KEY n'est pas définie.")

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature, "responseMimeType": "application/json"},
    }

    derniere_erreur = None
    for tentative in range(3):
        try:
            timeout = aiohttp.ClientTimeout(total=60)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, headers=headers, json=payload) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status != 200:
                        message = (data.get("error", {}) or {}).get("message", "") if isinstance(data, dict) else ""
                        raise RuntimeError(f"Gemini a répondu {resp.status} : {message[:200]}")
            texte = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            if texte.startswith("```"):
                texte = texte.strip("`")
                if texte.lower().startswith("json"):
                    texte = texte[4:]
            return json.loads(texte)
        except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, KeyError, IndexError, json.JSONDecodeError) as e:
            derniere_erreur = e
            await asyncio.sleep(2 * (tentative + 1))
    raise RuntimeError(f"Échec Gemini après 3 tentatives : {derniere_erreur}")


def _json_lire(chemin, defaut):
    try:
        with open(chemin, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return defaut


def _json_ecrire(chemin, data):
    try:
        tmp = chemin + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, chemin)
    except OSError as e:
        print(f"⚠️ Impossible d'écrire {os.path.basename(chemin)} : {e}")


_mots_data = _json_lire(MOTS_FICHIER, {})
MOTS_OK = set(_mots_data.get("ok", []))      # mots validés par Gemini
MOTS_KO = set(_mots_data.get("ko", []))      # mots refusés par Gemini


def mots_cache_sauver():
    _json_ecrire(MOTS_FICHIER, {"ok": sorted(MOTS_OK), "ko": sorted(MOTS_KO)})


async def gemini_mots_valides(mots, connus_ok=frozenset()):
    """Demande à Gemini quels mots existent en français. Renvoie {mot: True/False/None} (None = Gemini indisponible)."""
    mots = list(dict.fromkeys(m.lower() for m in mots))
    a_demander = [m for m in mots if m not in MOTS_OK and m not in MOTS_KO and m not in connus_ok]
    if a_demander and GEMINI_API_KEY:
        for debut in range(0, len(a_demander), 40):
            lot = a_demander[debut:debut + 40]
            prompt = (
                "Tu es un vérificateur de dictionnaire de français (type Scrabble / Larousse).\n"
                "Pour chaque mot de la liste (écrit SANS accents), dis s'il existe en français : nom commun, adjectif, verbe "
                "(infinitif ou forme conjuguée), pluriels et féminins acceptés. Les noms propres, abréviations, mots anglais, "
                "mots inventés et fautes d'orthographe sont refusés. Un mot sans accents est valide s'il correspond à un mot "
                "français une fois les accents remis.\n"
                f"Liste : {json.dumps(lot, ensure_ascii=False)}\n"
                "Réponds uniquement par un objet JSON {\"mot\": true ou false} contenant exactement ces mots."
            )
            try:
                data = await gemini_json(prompt, temperature=0)
            except RuntimeError as e:
                print(f"⚠️ Validation Gemini impossible : {e}")
                break
            if isinstance(data, dict) and isinstance(data.get("mots"), dict):
                data = data["mots"]
            if not isinstance(data, dict):
                continue
            retour = {str(k).lower(): v for k, v in data.items()}
            for m in lot:
                v = retour.get(m)
                if v is True:
                    MOTS_OK.add(m)
                elif v is False:
                    MOTS_KO.add(m)
        mots_cache_sauver()
    resultat = {}
    for m in mots:
        if m in MOTS_OK or m in connus_ok:
            resultat[m] = True
        elif m in MOTS_KO:
            resultat[m] = False
        else:
            resultat[m] = None
    return resultat


# ------------------------------------------
# 🔤 ÉCHELLE : D'UN JOUEUR (OU D'UN MOT) À UN AUTRE
# ------------------------------------------
# Règle : on change UNE lettre à la fois (même place), et chaque étape est un mot qui existe.
# Les mots proposés sont d'abord comparés à ce petit dictionnaire (rapide), puis à Gemini s'ils n'y sont pas.
ECHELLE_TXT = """
air ail ami ane arc art axe bac bal bar bas bat bec bel bis bol bon bus but cap car cas cep cet col cor cou cri cru
des dix don dos dur eau est fer feu fil fin fou gag gaz gel gin gui gym ici ile jeu jus kit lac las lie lin lit loi lot
lui mal mat mer mes mot mur nez nid non nos nue nul ode oie ont pas pie pin pis pli pot pur rat riz roi rue sac sec sel
ses six sol son sot sou sur tas tes tic tir ton top tri une vin vol vos vue coq nom zoo
abri acte aide aile aime aire amas ange anse apte arme aube auto avec aval aveu bain banc base beau bien bise
bleu bloc bois bond bord bout bras brin brut buse buts cage cale camp cane cape cave cela cent cerf chat chef chez cher
cire cite clan clef clos club coin cour cout cube cure cuir cuit dame dans date daim dent dire dome dont dose doux drap
dune dure duel eaux echo elan elle epee etat etre exil face fait faux file film fils fine flan flot foin fois fond font
foot fort four fuir gaie gain gant gare gaze gens gite gele gris gros guet haie halo hall hate haut hier huit huis idee
ilot joie joli joue jour jupe juge juin jazz kilo laid lame lard lent lest leur lien lieu lion lire loge loin loup lune
luxe main mais male mare mari mars meme menu mere mets mien midi mine mise mite mode mois mont mort moue mule nage nain
noce noir noix nord note nous nuit obus ocre onde once orge ours oval page paie pain pair paix pale pape parc part pate
pays peau pere perd peur pile pire pion pipe pied plan plat plus pneu poil pois pole pont pore port pose pour pris prix
puce puis pull pure quai quel race rage rame rang rare rate reel rein reve rien rime robe rock role rond rose roue roux
ruse rude sage sain sale sans sauf saut seau sein sens sept sien site soda soie soif soin soit sort suis tact taxe tenu
tete thym tige tire toit tome tour tout trac tram trio trop trou tube tuer type vaut veau vent vert vers vide vile vite
voie voir voix vole vote vrai zero zone jeux tirs goal demi cinq ciel gras grue
acier actes adieu aider aigle aimer alibi allez aller amant amour ample ancre angle anges appel arbre armes arret
asile atout autre avant avion avoir avril bague balle balai banal bande barbe barre basse bases bijou blanc blond boire
boite bonne botte boule brave brise bruit brune brute cadre calme canal canne carte casse cause cedre celle chaud chaux
chair chant chaos chats chene chien choix chose cible clair clefs clown coach coeur coins colle corps corde corne
coude coupe coups cours court cuire dalle dames danse dates debut dents dette deuil digue doigt donne douce doute drame
droit dunes ecole ecran effet elite email envie epais epoux essai etage etape etude exact faire fable farce fatal fauve
faute femme ferme fetes fiche fille final finir fleur foire folie force forme forts fosse foule foyer frais franc froid
fruit fusil gaine garde gares gazon geler genou genre gifle glace gorge grace grain grand grave grise guide
gaffe gants haine halle haute herbe heros heure hiver homme honte hotel huile ideal image jambe jaune jeudi jeune joint
joues jouer jours juger jurer label laine lance large larme lasse laver lecon lente lever libre lieux ligne lisse livre
local loger lourd loupe luire lutte lundi magie maire mange manie marge masse match matin mener merci metre meute mince
mixte modes moins monde moral morne morts motif moule moyen musee nager naive neige nerfs neuve niche noble noces noeud
noire noter nuage nuits objet ocean odeur offre ombre ongle opera ordre orgue ouest outil ouvre pages paire palme panne
parle parts passe pause peine peint perdu perte petit phare photo piano piece pieds piste place plage plaie plans plein
pluie plume poche poeme poids point poire poule porte poser poste pouce prend prime prise proie prune puits punir quart
queue radio rampe rater rayon regle reine rente repas reste rever rives robes roche ronde rouge route royal ruine sable
sabre sacre saint salle sauce saule saute sauts savon scene selle singe sirop socle soeur soins solde sonne sorte souci
soupe sport stade stage style sucre sujet super table tache taire talon tante tapis tarte tasse taupe teint tenir tente
terme terre tigre tirer titre toile tombe tonne torse tours trace train trait trame tuile tulle tuyau union usage usine
utile vache vague valet valse veine vente verre verte vieux ville vingt viole vitre vivre voile volet votre vouer zebre
zones ligue tacle gagne
"""
ECHELLE_VOCAB = frozenset(ECHELLE_TXT.split())

# Noms de joueurs (sans accents, en minuscules) : acceptés comme mots d'étape et utilisés pour les défis « joueur → joueur ».
ECHELLE_NOMS = frozenset("""
messi kane zidane pogba henry cantona drogba platini pele xavi raul ronaldo neymar mbappe benzema griezmann ramos pique
puyol iniesta busquets kaka rooney giggs scholes beckham gerrard lampard terry shearer owen salah mane firmino hazard
lukaku courtois modric rakitic suarez cavani falcao neuer kroos muller klose ballack lahm maldini baggio totti pirlo
buffon nesta cannavaro inzaghi vieri rossi sneijder robben cruyff bergkamp kluivert seedorf davids essien weah toure
diouf makelele vieira pires wiltord trezeguet thuram desailly blanc lizarazu deschamps barthez lloris giroud matuidi
kante varane umtiti coman dembele tchouameni camavinga saliba rabiot ribery nasri cisse gignac payet lacazette fekir
dugarry djorkaeff karembeu figo eusebio garrincha romario rivaldo cafu dida zico socrates kempes batistuta crespo aimar
riquelme tevez aguero otamendi hagi stoichkov shevchenko nedved cech rosicky yashin zola gullit rijkaard koeman
overmars stam kuyt alonso villa torres fabregas silva mata casillas carvajal isco asensio morata pedri gavi yamal
haaland odegaard bellingham foden saka rice mount grealish sterling vardy maguire walker stones pickford kompany
vinicius rodrygo militao valverde bernardo cancelo dias leao ederson alisson fabinho jesus martinelli
""".split())

# Défis « mots » toujours disponibles (au moins 3 changements, vérifiés avec le dictionnaire ci-dessus).
ECHELLE_DEFIS = [
    ("but", "mot"), ("but", "sac"), ("jeu", "mot"), ("but", "top"),
    ("foot", "vert"), ("foot", "coin"), ("foot", "tirs"), ("foot", "aile"),
    ("tirs", "aile"), ("cage", "aile"), ("cage", "paix"), ("main", "coin"),
    ("balle", "faute"), ("balle", "tacle"), ("faute", "tacle"),
]


# Défis « joueur → joueur » déjà vérifiés (chaque étape est un mot du dictionnaire ci-dessus ou un nom de joueur).
ECHELLE_DEFIS_JOUEURS_BASE = [
    ["kane", "cane", "cale", "pale", "pele"],
    ["kane", "cane", "cage", "rage", "race", "rice"],
    ["kante", "tante", "tente", "vente", "verte", "verre", "terre", "terry"],
    ["mane", "male", "pale", "pele"],
    ["mane", "mare", "rare", "race", "rice"],
    ["pele", "pale", "page", "rage", "race", "rice"],
]


def echelle_defis_joueurs():
    """Tous les défis joueurs prêts à jouer : ceux fournis avec le bot + ceux vérifiés par /echelle_preparer."""
    defis, _ = echelle_charger_joueurs()
    tous = [{"depart": c[0], "arrivee": c[-1], "chaine": c} for c in ECHELLE_DEFIS_JOUEURS_BASE]
    deja = {(d["depart"], d["arrivee"]) for d in tous}
    return tous + [d for d in defis if (d["depart"], d["arrivee"]) not in deja]


def echelle_motifs(mots):
    """Index (début, fin, longueur) -> mots, pour trouver rapidement les voisins d'un mot."""
    index = collections.defaultdict(list)
    for m in mots:
        for i in range(len(m)):
            index[(m[:i], m[i + 1:], len(m))].append(m)
    return index


def echelle_voisin(a: str, b: str) -> bool:
    """Vrai si les deux mots ont la même longueur et diffèrent d'UNE seule lettre (à la même place)."""
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1


def echelle_plus_court(depart: str, arrivee: str, index):
    """Plus court chemin (liste de mots) entre deux mots, en passant par les mots de l'index, ou None."""
    precedent = {depart: None}
    file = collections.deque([depart])
    while file:
        mot = file.popleft()
        if mot == arrivee:
            chemin = []
            while mot is not None:
                chemin.append(mot)
                mot = precedent[mot]
            return chemin[::-1]
        for i in range(len(mot)):
            for voisin in index.get((mot[:i], mot[i + 1:], len(mot)), []):
                if voisin not in precedent:
                    precedent[voisin] = mot
                    file.append(voisin)
    return None


def echelle_mots_connus() -> set:
    """Mots acceptés sans appeler Gemini : dictionnaire, noms de joueurs, mots déjà validés."""
    return set(ECHELLE_VOCAB) | set(ECHELLE_NOMS) | MOTS_OK


def echelle_analyser(depart: str, arrivee: str, texte: str):
    """Vérifie la chaîne proposée SANS Gemini. Renvoie (erreur, chaine_complete, mots_inconnus)."""
    mots = [normaliser(m) for m in re.findall(r"[^\W\d_]+", texte or "")]
    if mots and mots[0] == depart:
        mots = mots[1:]
    if mots and mots[-1] == arrivee:
        mots = mots[:-1]
    if not mots:
        return "❌ Écris les mots d'étape, dans l'ordre (par exemple : `bat bas`).", None, []
    if len(mots) > 25:
        return "❌ Ta chaîne est beaucoup trop longue.", None, []
    chaine = [depart] + mots + [arrivee]
    for mot in mots:
        if len(mot) != len(depart):
            return f"❌ **{mot.upper()}** n'a pas **{len(depart)} lettres**.", None, []
    if len(set(chaine)) != len(chaine):
        return "❌ Tu passes deux fois par le même mot.", None, []
    for a, b in zip(chaine, chaine[1:]):
        if not echelle_voisin(a, b):
            return f"❌ **{a.upper()} → {b.upper()}** : il faut changer **une seule lettre** à chaque étape.", None, []
    connus = echelle_mots_connus()
    inconnus = []
    for mot in mots:
        if mot in MOTS_KO and mot not in connus:
            return f"❌ **{mot.upper()}** n'existe pas dans le dictionnaire.", None, []
        if mot not in connus:
            inconnus.append(mot)
    return None, chaine, inconnus


# ----- défis entre noms de joueurs : préparés par Gemini puis VÉRIFIÉS avant d'être enregistrés -----

def echelle_charger_joueurs():
    data = _json_lire(ECHELLE_FICHIER, {})
    return data.get("defis", []), [tuple(x) for x in data.get("echecs", [])]


def echelle_sauver_joueurs(defis, echecs):
    _json_ecrire(ECHELLE_FICHIER, {"defis": defis, "echecs": [list(x) for x in echecs]})


async def echelle_valider_chaine(chaine) -> bool:
    """Chaîne complète (extrémités comprises) : 1 lettre d'écart à chaque pas, mots tous valides (vérifiés par Gemini si besoin)."""
    if len(chaine) < 4 or len(set(chaine)) != len(chaine):
        return False
    if not all(echelle_voisin(a, b) for a, b in zip(chaine, chaine[1:])):
        return False
    erreur, _, inconnus = echelle_analyser(chaine[0], chaine[-1], " ".join(chaine[1:-1]))
    if erreur:
        return False
    if inconnus:
        res = await gemini_mots_valides(inconnus)
        if not all(v is True for v in res.values()):
            return False
    return True


async def echelle_gemini_chaine(depart: str, arrivee: str):
    """Demande une chaîne à Gemini (à vérifier ensuite !)."""
    prompt = (
        f"Trouve une chaîne de mots qui relie « {depart} » à « {arrivee} » (jeu de l'échelle de mots / word ladder).\n"
        f"Règles : tous les mots ont {len(depart)} lettres ; à chaque étape on change EXACTEMENT UNE lettre (à la même place) ; "
        "les mots intermédiaires sont des mots français courants qui existent (pas de noms propres, sauf des noms de famille "
        "de footballeurs très connus) ; entre 2 et 6 mots intermédiaires ; écris tout en minuscules, sans accents.\n"
        f"Réponds uniquement en JSON : {{\"chaine\": [\"{depart}\", ..., \"{arrivee}\"]}} ou {{\"chaine\": null}} si tu n'en trouves pas."
    )
    try:
        data = await gemini_json(prompt, temperature=0.2)
    except RuntimeError:
        return None
    chaine = data.get("chaine") if isinstance(data, dict) else None
    if not isinstance(chaine, list) or not all(isinstance(m, str) for m in chaine):
        return None
    chaine = [normaliser(m) for m in chaine]
    if not chaine or chaine[0] != depart or chaine[-1] != arrivee:
        return None
    return chaine


@bot.tree.command(name="echelle_preparer", description="(Orga) Prépare des défis « joueur → joueur » : Gemini cherche, le bot vérifie avant d'enregistrer")
@app_commands.describe(essais="Nombre de paires de joueurs à essayer (défaut : 12)")
async def slash_echelle_preparer(interaction: discord.Interaction, essais: app_commands.Range[int, 1, 40] = 12):
    if not is_staff(interaction.user):
        await interaction.response.send_message("⛔ Réservé aux admins et aux orgas.", ephemeral=True)
        return
    if echelle_preparation_en_cours:
        await interaction.response.send_message("⏳ Une préparation est déjà en cours.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    echelle_preparation_en_cours.append(True)
    try:
        defis, echecs = echelle_charger_joueurs()
        deja = {(d["depart"], d["arrivee"]) for d in defis} | set(echecs) | {(c[0], c[-1]) for c in ECHELLE_DEFIS_JOUEURS_BASE}
        deja |= {(b, a) for a, b in deja}
        noms = sorted(ECHELLE_NOMS)
        paires = []
        for i, a in enumerate(noms):
            for b in noms[i + 1:]:
                if len(a) == len(b) and len(a) >= 4 and (a, b) not in deja:
                    ecart = sum(x != y for x, y in zip(a, b))
                    if 2 <= ecart <= len(a) - 1:
                        paires.append((ecart, random.random(), a, b))
        paires.sort()       # d'abord les paires dont les noms se ressemblent le plus : plus de chances de réussir
        candidates = [(a, b) for _, _, a, b in paires[:max(essais * 3, 30)]]
        random.shuffle(candidates)
        trouvees, tentatives = [], 0
        index = echelle_motifs(echelle_mots_connus())
        for a, b in candidates[:essais]:
            tentatives += 1
            chaine = echelle_plus_court(a, b, index)       # 1) d'abord avec ma liste (gratuit)
            if chaine and len(chaine) < 4:
                chaine = None
            if not chaine and GEMINI_API_KEY:              # 2) sinon Gemini propose, le bot vérifie
                chaine = await echelle_gemini_chaine(a, b)
            if chaine and await echelle_valider_chaine(chaine):
                defis.append({"depart": a, "arrivee": b, "chaine": chaine})
                trouvees.append(chaine)
            else:
                echecs.append((a, b))
            echelle_sauver_joueurs(defis, echecs)
    finally:
        echelle_preparation_en_cours.clear()

    lignes = [f"✅ **{len(trouvees)}** défi(s) vérifié(s) ajouté(s) sur **{tentatives}** paire(s) essayée(s). "
              f"Total prêt à jouer : **{len(defis) + len(ECHELLE_DEFIS_JOUEURS_BASE)}**."]
    lignes += [f"• {' → '.join(m.upper() for m in c)}" for c in trouvees[:15]]
    if not GEMINI_API_KEY:
        lignes.append("⚠️ `GEMINI_API_KEY` n'est pas défini : seuls les chemins trouvés avec ma liste ont pu être testés.")
    await interaction.followup.send("\n".join(lignes)[:1900], ephemeral=True)


echelle_preparation_en_cours = []


class EchelleModal(discord.ui.Modal):
    chaine = discord.ui.TextInput(
        label="Tes mots d'étape, dans l'ordre",
        style=discord.TextStyle.paragraph,
        placeholder="Exemple : bat bas  (sépare les mots par des espaces)",
        max_length=300,
    )

    def __init__(self, vue):
        super().__init__(title="🔤 Ta chaîne de mots")
        self.vue = vue

    async def on_submit(self, interaction: discord.Interaction):
        vue = self.vue
        if vue.fini:
            await interaction.response.send_message("⌛ Ce défi est terminé.", ephemeral=True)
            return
        erreur, chaine, inconnus = echelle_analyser(vue.depart, vue.arrivee, str(self.chaine.value))
        differe = False
        if not erreur and inconnus:
            # mots absents de mon petit dictionnaire : Gemini tranche (réponse en mémoire pour la suite)
            await interaction.response.defer(ephemeral=True)
            differe = True
            res = await gemini_mots_valides(inconnus)
            for mot, valide in res.items():
                if valide is False:
                    erreur = f"❌ **{mot.upper()}** n'existe pas dans le dictionnaire."
                    break
                if valide is None:
                    erreur = (f"❌ Je n'arrive pas à vérifier **{mot.upper()}** pour l'instant. "
                              "Essaie un mot plus courant, ou réessaie dans un instant.")
                    break

        async def repondre(texte):
            if differe:
                await interaction.followup.send(texte, ephemeral=True)
            else:
                await interaction.response.send_message(texte, ephemeral=True)

        if erreur:
            await repondre(erreur + "\n*Tu peux réessayer tant que le défi est ouvert.*")
            return
        if vue.fini or vue.gagnant is not None:      # (re)vérifié après l'attente de Gemini : un seul gagnant possible
            await repondre("⌛ Quelqu'un a trouvé juste avant toi, ou le temps est écoulé !")
            return
        vue.gagnant, vue.chaine = interaction.user, chaine
        vue.fini = True
        vue.event.set()
        await repondre("🎉 Chaîne valide, bravo !")


class EchelleView(View):
    def __init__(self, depart: str, arrivee: str):
        super().__init__(timeout=None)
        self.depart, self.arrivee = depart, arrivee
        self.gagnant = None
        self.chaine = None
        self.fini = False
        self.event = asyncio.Event()

    @discord.ui.button(label="✍️ Proposer ma chaîne", style=discord.ButtonStyle.primary)
    async def proposer(self, interaction: discord.Interaction, button: Button):
        if self.fini:
            await interaction.response.send_message("⌛ Ce défi est terminé.", ephemeral=True)
            return
        await interaction.response.send_modal(EchelleModal(self))


@bot.tree.command(name="echelle", description="🔤 Passe d'un joueur (ou d'un mot) à un autre en changeant une seule lettre à chaque étape !")
@app_commands.describe(
    manches="Nombre de défis (défaut : 3)",
    temps="Secondes par défi (défaut : 120)",
    theme="Joueurs (défis vérifiés par /echelle_preparer) ou simples mots"
)
@app_commands.choices(theme=[
    app_commands.Choice(name="⚽ Noms de joueurs", value="joueurs"),
    app_commands.Choice(name="🔤 Mots du foot", value="mots"),
])
async def slash_echelle(
    interaction: discord.Interaction,
    manches: app_commands.Range[int, 1, 10] = 3,
    temps: app_commands.Range[int, 30, 600] = 120,
    theme: app_commands.Choice[str] = None
):
    theme_val = (theme.value if hasattr(theme, "value") else theme) or "joueurs"
    defis_joueurs = echelle_defis_joueurs()
    note = ""
    if theme_val == "joueurs" and not defis_joueurs:
        theme_val = "mots"
        note = "\nℹ️ *Aucun défi de joueurs n'est encore prêt : on joue avec des mots du foot. Un orga peut lancer `/echelle_preparer`.*"

    if theme_val == "joueurs":
        reserve = [(d["depart"], d["arrivee"], d.get("chaine")) for d in defis_joueurs]
    else:
        reserve = [(a, b, None) for a, b in ECHELLE_DEFIS]
    defis = random.sample(reserve, min(manches, len(reserve)))

    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    scores = {}
    index = echelle_motifs(echelle_mots_connus())
    await interaction.response.send_message(
        f"🔤 **ÉCHELLE {'DE JOUEURS' if theme_val == 'joueurs' else 'DE MOTS'}** — {len(defis)} défi(s), {temps}s chacun.\n"
        "Pars du **départ** et arrive à l'**arrivée** en **changeant une seule lettre à chaque étape**. "
        "Chaque étape doit être un mot qui existe (ou un nom de joueur).\n"
        "Exemple : **BUT → BAT → BAS → PAS**\n"
        "Clique sur le bouton et écris tes mots d'étape (en secret). Le premier qui trouve une chaîne valide gagne ! "
        "Chaîne la plus courte possible = point en plus." + note
    )

    try:
        for numero, (depart, arrivee, ref) in enumerate(defis, start=1):
            await asyncio.sleep(2)
            courte = echelle_plus_court(depart, arrivee, index)
            if ref and (not courte or len(ref) < len(courte)):
                courte = ref
            courte = courte or [depart, arrivee]
            view = EchelleView(depart, arrivee)
            msg = await channel.send(embed=discord.Embed(
                title=f"🔤 Défi {numero}/{len(defis)}",
                description=(f"# {depart.upper()}  ➜  {arrivee.upper()}\n"
                             f"Mots de **{len(depart)} lettres** · il faut au minimum **{len(courte) - 1} changements**.\n"
                             f"⏳ **{temps} secondes**"),
                color=discord.Color.teal()
            ), view=view)

            try:
                await asyncio.wait_for(view.event.wait(), timeout=temps)
            except asyncio.TimeoutError:
                pass
            view.fini = True
            for enfant in view.children:
                enfant.disabled = True
            try:
                await msg.edit(view=view)
            except discord.HTTPException:
                pass

            solution = " → ".join(m.upper() for m in courte)
            if view.gagnant:
                optimale = len(view.chaine) <= len(courte)
                points = 3 if optimale else 2
                scores[view.gagnant.id] = scores.get(view.gagnant.id, 0) + points
                await channel.send(
                    f"✅ {view.gagnant.mention} a trouvé en **{len(view.chaine) - 1} changements** : "
                    f"{' → '.join(m.upper() for m in view.chaine)}\n"
                    f"{'⭐ Chaîne la plus courte ! **+3 pts**' if optimale else '**+2 pts**'}\n"
                    f"💡 Plus court chemin connu : {solution}"
                )
            else:
                await channel.send(f"⌛ Temps écoulé ! Un chemin possible : **{solution}**")
    finally:
        parties_en_cours.discard(channel.id)

    await channel.send(embed=discord.Embed(
        title="🏆 Classement — Échelle",
        description=format_scores(scores),
        color=discord.Color.gold()
    ))


# ------------------------------------------
# 🔢 LE COMPTE EST BON : LES RECORDS DES JOUEURS
# ------------------------------------------
# Le nombre à atteindre est un record de joueur : il est CACHÉ, les joueurs doivent le deviner (on ne donne que le libellé). ⚠️ Vérifie/complète ces chiffres si tu veux : (libellé, valeur)
CHIFFRES_RECORDS = [
    ("le nombre de matchs de Xavi avec le FC Barcelone", 767),
    ("le nombre de matchs de Lionel Messi avec le FC Barcelone", 778),
    ("le nombre de buts de Lionel Messi avec le FC Barcelone", 672),
    ("le nombre de matchs d'Andrés Iniesta avec le FC Barcelone", 674),
    ("le nombre de matchs de Sergio Busquets avec le FC Barcelone", 722),
    ("le nombre de matchs d'Iker Casillas avec le Real Madrid", 725),
    ("le nombre de matchs de Raúl avec le Real Madrid", 741),
    ("le nombre de buts de Raúl avec le Real Madrid", 323),
    ("le nombre de buts de Karim Benzema avec le Real Madrid", 354),
    ("le nombre de buts de Cristiano Ronaldo avec le Real Madrid", 450),
    ("le nombre de buts de Cristiano Ronaldo en Ligue des champions", 140),
    ("le nombre de buts de Lionel Messi en Ligue des champions", 129),
    ("le nombre de matchs de Francesco Totti avec l'AS Roma", 786),
    ("le nombre de buts de Francesco Totti avec l'AS Roma", 307),
    ("le nombre de matchs de Paolo Maldini avec l'AC Milan", 902),
    ("le nombre de matchs de Ryan Giggs avec Manchester United", 963),
    ("le nombre de buts de Wayne Rooney avec Manchester United", 253),
    ("le nombre de buts de Thierry Henry avec Arsenal", 228),
    ("le nombre de buts d'Alan Shearer en Premier League", 260),
    ("le nombre de buts de Gerd Müller en Bundesliga", 365),
]
CHIFFRES_PETITS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10] * 2
CHIFFRES_GRANDS = [25, 50, 75, 100]
CHIFFRES_ESSAIS_MAX = 3   # essais par joueur et par manche (le nombre à trouver est caché : pas de tirage au hasard à l'infini)


def chiffres_atteignables(plaques) -> set:
    """Tous les résultats entiers positifs que l'on peut obtenir avec ces plaques (règles du Compte est bon)."""
    vus = set()
    atteints = set()

    def rec(valeurs):
        cle = tuple(sorted(valeurs))
        if cle in vus:
            return
        vus.add(cle)
        atteints.update(valeurs)
        n = len(valeurs)
        for i in range(n):
            for j in range(i + 1, n):
                a, b = valeurs[i], valeurs[j]
                reste = [valeurs[k] for k in range(n) if k != i and k != j]
                resultats = {a + b, a * b}
                if a != b:
                    resultats.add(abs(a - b))
                if b and a % b == 0:
                    resultats.add(a // b)
                if a and b % a == 0:
                    resultats.add(b // a)
                for r in resultats:
                    if r > 0:
                        rec(reste + [r])

    rec(list(plaques))
    return atteints


def chiffres_solution(plaques, cible: int):
    """Une façon d'obtenir exactement la cible (texte), ou None."""
    vus = set()

    def rec(items):
        for valeur, texte in items:
            if valeur == cible:
                return texte
        cle = tuple(sorted(v for v, _ in items))
        if cle in vus:
            return None
        vus.add(cle)
        n = len(items)
        for i in range(n):
            for j in range(i + 1, n):
                (a, ta), (b, tb) = items[i], items[j]
                reste = [items[k] for k in range(n) if k != i and k != j]
                options = [(a + b, f"({ta} + {tb})"), (a * b, f"({ta} × {tb})")]
                if a != b:
                    grand, petit = ((a, ta), (b, tb)) if a > b else ((b, tb), (a, ta))
                    options.append((grand[0] - petit[0], f"({grand[1]} − {petit[1]})"))
                if b and a % b == 0:
                    options.append((a // b, f"({ta} ÷ {tb})"))
                if a and b % a == 0:
                    options.append((b // a, f"({tb} ÷ {ta})"))
                for valeur, texte in options:
                    if valeur > 0:
                        trouve = rec(reste + [(valeur, texte)])
                        if trouve:
                            return trouve
        return None

    texte = rec([(p, str(p)) for p in plaques])
    if texte and texte.startswith("(") and texte.endswith(")"):
        texte = texte[1:-1]
    return texte


def chiffres_tirage(records_dispos):
    """Tire 6 plaques et un record qu'on peut atteindre EXACTEMENT avec elles. Renvoie (plaques, (libellé, valeur)) ou None."""
    for _ in range(60):
        nb_grands = random.choice([1, 2, 2, 3, 3, 4])
        plaques = random.sample(CHIFFRES_GRANDS, nb_grands) + random.sample(CHIFFRES_PETITS, 6 - nb_grands)
        atteints = chiffres_atteignables(plaques)
        possibles = [r for r in records_dispos if r[1] in atteints]
        if possibles:
            random.shuffle(plaques)
            return plaques, random.choice(possibles)
    return None


class CalculErreur(Exception):
    pass


def chiffres_evaluer(texte: str, plaques):
    """Calcule l'expression du joueur en respectant les règles. Renvoie le résultat ou lève CalculErreur."""
    brut = (texte or "").strip().lower()
    brut = brut.replace("×", "*").replace("x", "*").replace("÷", "/").replace(":", "/").replace("−", "-").replace("–", "-")
    brut = brut.replace(" ", "")
    if not brut or len(brut) > 120:
        raise CalculErreur("Écris un calcul, par exemple `(100+25)*6-8`.")
    if not re.fullmatch(r"[0-9+\-*/()]+", brut):
        raise CalculErreur("Utilise uniquement des nombres, + − × ÷ et des parenthèses.")
    try:
        arbre = ast.parse(brut, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        raise CalculErreur("Je n'arrive pas à lire ce calcul (parenthèse oubliée ?).")

    utilises = []

    def ev(noeud):
        if isinstance(noeud, ast.Expression):
            return ev(noeud.body)
        if isinstance(noeud, ast.Constant) and type(noeud.value) is int:
            utilises.append(noeud.value)
            return noeud.value
        if isinstance(noeud, ast.BinOp):
            a, b = ev(noeud.left), ev(noeud.right)
            if isinstance(noeud.op, ast.Add):
                return a + b
            if isinstance(noeud.op, ast.Mult):
                return a * b
            if isinstance(noeud.op, ast.Sub):
                if a - b <= 0:
                    raise CalculErreur(f"{a} − {b} n'est pas positif : les résultats intermédiaires doivent rester positifs.")
                return a - b
            if isinstance(noeud.op, ast.Div):
                if b == 0 or a % b:
                    raise CalculErreur(f"{a} ÷ {b} ne tombe pas juste : les divisions doivent être exactes.")
                return a // b
        raise CalculErreur("Opération non autorisée (seulement + − × ÷ et parenthèses).")

    try:
        resultat = ev(arbre)
    except CalculErreur:
        raise
    except (RecursionError, MemoryError, OverflowError):
        raise CalculErreur("Calcul trop compliqué.")
    dispo = collections.Counter(plaques)
    for nombre, nb in collections.Counter(utilises).items():
        if nb > dispo.get(nombre, 0):
            raise CalculErreur(f"Tu utilises le **{nombre}** plus de fois que tu ne l'as (ou tu ne l'as pas).")
    return resultat


class ChiffresModal(discord.ui.Modal):
    calcul = discord.ui.TextInput(
        label="Ton calcul",
        placeholder="Exemple : (100+25)*6-8   (× ÷ + − et parenthèses)",
        max_length=120,
    )

    def __init__(self, vue):
        super().__init__(title="🧮 Ton calcul")
        self.vue = vue

    async def on_submit(self, interaction: discord.Interaction):
        vue = self.vue
        if vue.fini:
            await interaction.response.send_message("⌛ Cette manche est terminée.", ephemeral=True)
            return
        try:
            resultat = chiffres_evaluer(str(self.calcul.value), vue.plaques)
        except CalculErreur as e:
            await interaction.response.send_message(f"❌ {e}", ephemeral=True)
            return
        uid = interaction.user.id
        if vue.nb_essais.get(uid, 0) >= CHIFFRES_ESSAIS_MAX:
            await interaction.response.send_message(f"⛔ Tu as utilisé tes **{CHIFFRES_ESSAIS_MAX} essais** pour cette manche.", ephemeral=True)
            return
        vue.nb_essais[uid] = vue.nb_essais.get(uid, 0) + 1
        reste = CHIFFRES_ESSAIS_MAX - vue.nb_essais[uid]
        ecart = abs(resultat - vue.cible)
        maintenant = asyncio.get_running_loop().time() - vue.debut
        meilleur = vue.essais.get(uid)
        if meilleur is None or ecart < meilleur[0]:
            vue.essais[uid] = (ecart, maintenant)
        if ecart == 0 and vue.gagnant is None:
            vue.gagnant = interaction.user
            vue.temps_gagnant = maintenant
            vue.fini = True
            vue.event.set()
            await interaction.response.send_message("🎉 **Le compte est bon !**", ephemeral=True)
            return
        if ecart == 0:
            await interaction.response.send_message("⌛ Quelqu'un a trouvé juste avant toi !", ephemeral=True)
            return
        await interaction.response.send_message(
            f"🧮 Ton calcul donne **{resultat}**… mais ce n'est pas le bon nombre ! "
            + (f"Il te reste **{reste} essai(s)**." if reste else "C'était ton **dernier essai**."),
            ephemeral=True
        )


class ChiffresView(View):
    def __init__(self, plaques, cible: int):
        super().__init__(timeout=None)
        self.plaques, self.cible = list(plaques), cible
        self.essais = {}
        self.nb_essais = {}
        self.gagnant = None
        self.temps_gagnant = None
        self.fini = False
        self.event = asyncio.Event()
        self.debut = asyncio.get_running_loop().time()

    @discord.ui.button(label="🧮 Proposer mon calcul", style=discord.ButtonStyle.primary)
    async def proposer(self, interaction: discord.Interaction, button: Button):
        if self.fini:
            await interaction.response.send_message("⌛ Cette manche est terminée.", ephemeral=True)
            return
        await interaction.response.send_modal(ChiffresModal(self))


@bot.tree.command(name="chiffres", description="🔢 Le compte est bon : devine le record d'un joueur et trouve-le avec 6 nombres !")
@app_commands.describe(
    manches="Nombre de manches (défaut : 3)",
    temps="Secondes par manche (défaut : 120)"
)
async def slash_chiffres(
    interaction: discord.Interaction,
    manches: app_commands.Range[int, 1, 8] = 3,
    temps: app_commands.Range[int, 30, 600] = 120
):
    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    scores = {}
    restants = list(CHIFFRES_RECORDS)
    await interaction.response.send_message(
        f"🔢 **LE COMPTE EST BON — SPÉCIAL FOOT** — {manches} manche(s), {temps}s chacune.\n"
        "Je te donne un **record de joueur**, mais **pas le nombre** : à toi de le deviner, puis de le former avec les 6 nombres "
        "(chacun **une seule fois** au maximum) grâce à **+ − × ÷** et des parenthèses. "
        "Les résultats intermédiaires doivent rester **entiers et positifs**.\n"
        f"⚠️ **{CHIFFRES_ESSAIS_MAX} essais** par manche et par joueur : je te dirai seulement si c'est le bon nombre.\n"
        "🏆 Bon nombre = **10 pts** (le premier). Si personne ne trouve, le calcul le plus proche gagne : **7 pts** (à 5 près) ou **5 pts** (à 10 près)."
    )

    try:
        for numero in range(1, manches + 1):
            tirage = await asyncio.to_thread(chiffres_tirage, restants)
            if not tirage:
                await channel.send("😕 Je n'ai pas réussi à préparer une manche. Réessaie.")
                break
            plaques, record = tirage
            restants = [r for r in restants if r != record] or list(CHIFFRES_RECORDS)
            libelle, cible = record

            view = ChiffresView(plaques, cible)
            msg = await channel.send(embed=discord.Embed(
                title=f"🔢 Manche {numero}/{manches}",
                description=(f"❓ **Quel est {libelle} ?**\n"
                             "*Devine le nombre, puis forme-le avec tes 6 nombres.*\n\n"
                             f"🔢 Tes nombres : {'  '.join(f'**{p}**' for p in plaques)}\n\n"
                             f"⏳ **{temps} secondes**"),
                color=discord.Color.dark_blue()
            ), view=view)

            try:
                await asyncio.wait_for(view.event.wait(), timeout=temps)
            except asyncio.TimeoutError:
                pass
            view.fini = True
            for enfant in view.children:
                enfant.disabled = True
            try:
                await msg.edit(view=view)
            except discord.HTTPException:
                pass

            lignes = []
            if view.gagnant:
                scores[view.gagnant.id] = scores.get(view.gagnant.id, 0) + 10
                lignes.append(f"✅ {view.gagnant.mention} trouve le compte exact en **{int(view.temps_gagnant)} s** ! **+10 pts**")
            elif view.essais:
                meilleur = min(e[0] for e in view.essais.values())
                if meilleur <= 10:
                    pts = 7 if meilleur <= 5 else 5
                    for uid, (ecart, _) in view.essais.items():
                        if ecart == meilleur:
                            scores[uid] = scores.get(uid, 0) + pts
                            lignes.append(f"🥈 <@{uid}> est le plus proche (à **{ecart}**) : **+{pts} pts**")
                else:
                    lignes.append(f"😕 Personne n'est passé à moins de 10 (meilleur écart : {meilleur}).")
            else:
                lignes.append("⌛ Personne n'a proposé de calcul.")

            solution = await asyncio.to_thread(chiffres_solution, plaques, cible)
            lignes.append(f"\n🎯 La réponse était **{cible}** : {libelle} !")
            if solution:
                lignes.append(f"💡 Une solution : `{solution} = {cible}`")
            await channel.send(embed=discord.Embed(
                title="🧮 Résultat de la manche",
                description="\n".join(lignes),
                color=discord.Color.green() if view.gagnant else discord.Color.orange()
            ))
            await asyncio.sleep(3)
    finally:
        parties_en_cours.discard(channel.id)

    await channel.send(embed=discord.Embed(
        title="🏆 Classement — Le compte est bon",
        description=format_scores(scores),
        color=discord.Color.gold()
    ))


# ------------------------------------------
# 🔠 DES LETTRES : LE MOT LE PLUS LONG
# ------------------------------------------
LETTRES_VOYELLES = {"A": 9, "E": 15, "I": 8, "O": 6, "U": 6, "Y": 1}
LETTRES_CONSONNES = {"B": 2, "C": 2, "D": 3, "F": 2, "G": 2, "H": 2, "J": 1, "K": 1, "L": 5, "M": 3, "N": 6,
                     "P": 2, "Q": 1, "R": 6, "S": 6, "T": 6, "V": 2, "W": 1, "X": 1, "Z": 1}


def lettres_tirage(nb: int = 10) -> list:
    """Tire `nb` lettres (3 à 5 voyelles, comme à la télé), avec les fréquences du français."""
    nb_voyelles = random.choice([3, 4, 4, 5])
    voyelles = random.choices(list(LETTRES_VOYELLES), weights=list(LETTRES_VOYELLES.values()), k=nb_voyelles)
    consonnes = random.choices(list(LETTRES_CONSONNES), weights=list(LETTRES_CONSONNES.values()), k=nb - nb_voyelles)
    lettres = voyelles + consonnes
    random.shuffle(lettres)
    return lettres


def lettres_possible(mot: str, tirage) -> bool:
    """Le mot s'écrit-il avec les lettres du tirage (chaque lettre au plus autant de fois qu'elle est tirée) ?"""
    dispo = collections.Counter(tirage)
    return all(dispo[c] >= n for c, n in collections.Counter(mot.upper()).items())


def lettres_points(mot: str) -> int:
    return len(mot) * 2 if len(mot) >= 9 else len(mot)


class LettresModal(discord.ui.Modal):
    mot = discord.ui.TextInput(label="Ton mot", placeholder="Un seul mot, avec les lettres tirées", max_length=20)

    def __init__(self, vue):
        super().__init__(title="🔠 Ton mot")
        self.vue = vue

    async def on_submit(self, interaction: discord.Interaction):
        vue = self.vue
        if vue.fini:
            await interaction.response.send_message("⌛ Cette manche est terminée.", ephemeral=True)
            return
        mot = normaliser(str(self.mot.value)).replace(" ", "").upper()
        if not mot.isalpha() or len(mot) < 3:
            await interaction.response.send_message("❌ Écris un mot d'au moins 3 lettres (lettres seulement).", ephemeral=True)
            return
        if not lettres_possible(mot, vue.tirage):
            await interaction.response.send_message(
                f"❌ **{mot}** ne s'écrit pas avec les lettres tirées (chaque lettre ne peut servir qu'autant de fois qu'elle est tirée).",
                ephemeral=True)
            return
        vue.mots.setdefault(interaction.user.id, set()).add(mot)
        await interaction.response.send_message(
            f"✅ **{mot}** ({len(mot)} lettres) enregistré. Le dictionnaire sera vérifié à la fin. "
            "Tu peux proposer un mot plus long tant que le temps n'est pas écoulé.", ephemeral=True)


class LettresView(View):
    def __init__(self, tirage):
        super().__init__(timeout=None)
        self.tirage = list(tirage)
        self.mots = {}          # user_id -> {mots proposés}
        self.fini = False

    @discord.ui.button(label="✍️ Proposer un mot", style=discord.ButtonStyle.primary)
    async def proposer(self, interaction: discord.Interaction, button: Button):
        if self.fini:
            await interaction.response.send_message("⌛ Cette manche est terminée.", ephemeral=True)
            return
        await interaction.response.send_modal(LettresModal(self))


@bot.tree.command(name="lettres", description="🔠 Le mot le plus long : 10 lettres tirées au sort, trouve le meilleur mot !")
@app_commands.describe(
    manches="Nombre de manches (défaut : 3)",
    temps="Secondes par manche (défaut : 60)"
)
async def slash_lettres(
    interaction: discord.Interaction,
    manches: app_commands.Range[int, 1, 8] = 3,
    temps: app_commands.Range[int, 20, 300] = 60
):
    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    scores = {}
    await interaction.response.send_message(
        f"🔠 **DES LETTRES** — {manches} manche(s), {temps}s chacune.\n"
        "Je tire **10 lettres**. Trouve le **mot le plus long** avec ces lettres (chaque lettre autant de fois qu'elle est tirée). "
        "Clique sur le bouton pour proposer tes mots en secret.\n"
        "🏆 Le mot valide le plus long gagne autant de points que de lettres (**×2 à partir de 9 lettres**). "
        "Les mots sont vérifiés dans le dictionnaire à la fin de la manche."
    )

    try:
        for numero in range(1, manches + 1):
            await asyncio.sleep(2)
            tirage = lettres_tirage()
            view = LettresView(tirage)
            msg = await channel.send(embed=discord.Embed(
                title=f"🔠 Manche {numero}/{manches}",
                description=f"# {'  '.join(tirage)}\n\n⏳ **{temps} secondes**",
                color=discord.Color.dark_blue()
            ), view=view)
            await asyncio.sleep(temps)
            view.fini = True
            for enfant in view.children:
                enfant.disabled = True
            try:
                await msg.edit(view=view)
            except discord.HTTPException:
                pass

            # Vérification dictionnaire : les mots les plus longs d'abord
            candidats = sorted({m for ms in view.mots.values() for m in ms}, key=lambda m: (-len(m), m))[:60]
            statut = await gemini_mots_valides([m.lower() for m in candidats], connus_ok=ECHELLE_VOCAB)
            meilleurs = {}       # uid -> (mot, validite)
            for uid, ms in view.mots.items():
                valides = [m for m in ms if statut.get(m.lower()) is True]
                non_verifies = [m for m in ms if statut.get(m.lower()) is None]
                if valides:
                    meilleurs[uid] = (max(valides, key=len), True)
                elif non_verifies:
                    meilleurs[uid] = (max(non_verifies, key=len), None)
                elif ms:
                    meilleurs[uid] = (max(ms, key=len), False)

            lignes = []
            for uid, (mot, ok) in sorted(meilleurs.items(), key=lambda x: -len(x[1][0])):
                icone = "✅" if ok else ("⚠️" if ok is None else "❌")
                etat = "" if ok else (" *(non vérifié)*" if ok is None else " *(n'existe pas)*")
                lignes.append(f"{icone} <@{uid}> : **{mot}** ({len(mot)}){etat}")
            valides_ok = {uid: m for uid, (m, ok) in meilleurs.items() if ok}
            if valides_ok:
                record = max(len(m) for m in valides_ok.values())
                for uid, m in valides_ok.items():
                    if len(m) == record:
                        scores[uid] = scores.get(uid, 0) + lettres_points(m)
                        lignes.append(f"\n🏆 <@{uid}> remporte la manche avec **{m}** : **+{lettres_points(m)} pts**")
            elif not meilleurs:
                lignes.append("⌛ Personne n'a proposé de mot.")
            else:
                lignes.append("\n😕 Aucun mot valide cette manche.")
            if any(ok is None for _, ok in meilleurs.values()):
                lignes.append("⚠️ Certains mots n'ont pas pu être vérifiés (Gemini indisponible) : un orga peut trancher.")
            await channel.send(embed=discord.Embed(
                title="🔠 Résultat de la manche",
                description="\n".join(lignes) or "—",
                color=discord.Color.green() if valides_ok else discord.Color.orange()
            ))
            await asyncio.sleep(3)
    finally:
        parties_en_cours.discard(channel.id)

    await channel.send(embed=discord.Embed(
        title="🏆 Classement — Des lettres",
        description=format_scores(scores),
        color=discord.Color.gold()
    ))


# ------------------------------------------
# 🎩 PENDU DU FOOT
# ------------------------------------------
PENDU_MOTS = [
    ("MESSI", "Joueur"), ("MBAPPE", "Joueur"), ("ZIDANE", "Joueur"), ("BENZEMA", "Joueur"), ("GRIEZMANN", "Joueur"),
    ("RONALDINHO", "Joueur"), ("MARADONA", "Joueur"), ("CANTONA", "Joueur"), ("DROGBA", "Joueur"),
    ("BECKENBAUER", "Joueur"), ("IBRAHIMOVIC", "Joueur"), ("LEWANDOWSKI", "Joueur"), ("PLATINI", "Joueur"),
    ("BARCELONE", "Club"), ("LIVERPOOL", "Club"), ("JUVENTUS", "Club"), ("MARSEILLE", "Club"), ("ARSENAL", "Club"),
    ("CHELSEA", "Club"), ("DORTMUND", "Club"), ("BENFICA", "Club"), ("LEVERKUSEN", "Club"),
    ("MARACANA", "Stade"), ("WEMBLEY", "Stade"), ("ANFIELD", "Stade"), ("VELODROME", "Stade"), ("BERNABEU", "Stade"),
    ("PENALTY", "Terme de foot"), ("CORNER", "Terme de foot"), ("DRIBBLE", "Terme de foot"), ("GARDIEN", "Terme de foot"),
    ("SIFFLET", "Terme de foot"), ("CRAMPONS", "Terme de foot"), ("ATTAQUANT", "Terme de foot"),
    ("REMPLACANT", "Terme de foot"), ("TRIBUNE", "Terme de foot"), ("CHAMPIONNAT", "Terme de foot"),
    ("PRESSING", "Terme de foot"), ("COUPDEFRANC", "Terme de foot"),
]
PENDU_VIES = 7


def pendu_affichage(mot: str, trouvees: set) -> str:
    return " ".join(c if c in trouvees else "＿" for c in mot)


@bot.tree.command(name="pendu_foot", description="🎩 Pendu du foot : devine le joueur, le club, le stade ou le terme !")
@app_commands.describe(
    manches="Nombre de mots (défaut : 3)",
    temps="Secondes par mot (défaut : 120)"
)
async def slash_pendu_foot(
    interaction: discord.Interaction,
    manches: app_commands.Range[int, 1, 10] = 3,
    temps: app_commands.Range[int, 30, 600] = 120
):
    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    scores = {}
    mots = random.sample(PENDU_MOTS, min(manches, len(PENDU_MOTS)))
    await interaction.response.send_message(
        f"🎩 **PENDU DU FOOT** — {len(mots)} mot(s), {temps}s chacun, **{PENDU_VIES} erreurs** maximum.\n"
        "Écrivez **une lettre** dans le salon pour la proposer, ou le **mot entier** pour tenter de gagner (un mot entier raté ne coûte pas de vie). "
        "Celui qui trouve le mot (dernière lettre ou mot entier) gagne **2 pts**."
    )

    try:
        for numero, (mot, categorie) in enumerate(mots, start=1):
            await asyncio.sleep(2)
            trouvees, ratees = set(), []
            vainqueur = None

            def construire(titre_fin=None):
                vies = max(0, PENDU_VIES - len(ratees))
                return discord.Embed(
                    title=f"🎩 Mot {numero}/{len(mots)} — {categorie}",
                    description=(f"# {pendu_affichage(mot, trouvees)}\n"
                                 f"*({len(mot)} lettres)*\n\n"
                                 f"❤️ Vies : **{vies}/{PENDU_VIES}**\n"
                                 f"❌ Lettres ratées : {' '.join(ratees) if ratees else '—'}"
                                 + (f"\n\n{titre_fin}" if titre_fin else "")),
                    color=discord.Color.dark_teal()
                )

            msg = await channel.send(embed=construire())
            loop = asyncio.get_running_loop()
            fin = loop.time() + temps

            def check(m):
                if m.channel.id != channel.id or m.author.bot:
                    return False
                t = normaliser(m.content).replace(" ", "")
                return t.isalpha() and (len(t) == 1 or len(t) == len(mot))

            while vainqueur is None and len(ratees) < PENDU_VIES:
                reste = fin - loop.time()
                if reste <= 0:
                    break
                try:
                    m = await bot.wait_for("message", check=check, timeout=reste)
                except asyncio.TimeoutError:
                    break
                essai = normaliser(m.content).replace(" ", "").upper()
                if len(essai) == 1:
                    if essai in trouvees or essai in ratees:
                        continue
                    if essai in mot:
                        trouvees.add(essai)
                        if all(c in trouvees for c in mot):
                            vainqueur = m.author
                    else:
                        ratees.append(essai)
                else:
                    if essai == mot:
                        trouvees.update(mot)
                        vainqueur = m.author
                    # mot entier raté : pas de vie perdue (juste ❌), pour ne pas pénaliser les messages de discussion
                try:
                    await m.add_reaction("✅" if (essai in mot if len(essai) == 1 else essai == mot) else "❌")
                except discord.HTTPException:
                    pass
                try:
                    await msg.edit(embed=construire())
                except discord.HTTPException:
                    pass

            if vainqueur:
                scores[vainqueur.id] = scores.get(vainqueur.id, 0) + 2
                fin_txt = f"🏆 {vainqueur.mention} trouve **{mot}** ! **+2 pts**"
            else:
                fin_txt = f"💀 Perdu ! Le mot était **{mot}**."
            if vainqueur:
                trouvees.update(mot)
            try:
                await msg.edit(embed=construire())
            except discord.HTTPException:
                pass
            await channel.send(fin_txt)
    finally:
        parties_en_cours.discard(channel.id)

    await channel.send(embed=discord.Embed(
        title="🏆 Classement — Pendu du foot",
        description=format_scores(scores),
        color=discord.Color.gold()
    ))


# ------------------------------------------
# ❓ QUI SUIS-JE ? (JOUEURS DE FOOT)
# ------------------------------------------
# (nom affiché, [réponses acceptées], [5 indices du plus difficile au plus facile])
QUI_SUIS_JE = [
    ("Zinedine Zidane", ["zidane", "zinedine zidane", "zizou"], [
        "Je suis né à Marseille en 1972.",
        "Je jouais milieu de terrain, avec le numéro 10 en équipe de France.",
        "J'ai porté les maillots de Cannes, Bordeaux, la Juventus et le Real Madrid.",
        "J'ai marqué deux buts de la tête en finale de la Coupe du monde 1998.",
        "Mon coup de tête en finale de la Coupe du monde 2006 est resté célèbre."]),
    ("Diego Maradona", ["maradona", "diego maradona"], [
        "Je suis né en 1960 en Argentine.",
        "J'ai joué à Boca Juniors, au FC Barcelone et à Naples.",
        "Avec Naples, j'ai offert deux titres de champion d'Italie au club.",
        "J'ai gagné la Coupe du monde 1986 en étant capitaine de mon pays.",
        "Contre l'Angleterre en 1986, j'ai marqué avec « la main de Dieu »."]),
    ("Pelé", ["pele"], [
        "Je suis né en 1940 au Brésil.",
        "J'ai passé presque toute ma carrière à Santos.",
        "Je suis le seul joueur à avoir gagné trois Coupes du monde.",
        "J'ai gagné ma première Coupe du monde à 17 ans, en 1958.",
        "On m'appelle « O Rei », le Roi du football."]),
    ("Johan Cruyff", ["cruyff", "johan cruyff"], [
        "Je suis néerlandais.",
        "J'ai joué à l'Ajax Amsterdam puis au FC Barcelone.",
        "Je portais le numéro 14, un numéro rare à mon époque.",
        "J'ai une feinte à mon nom, inventée lors de la Coupe du monde 1974.",
        "Mon pays jouait le « football total »."]),
    ("Michel Platini", ["platini", "michel platini"], [
        "Je suis né en Lorraine, à Joeuf, en 1955.",
        "J'ai joué à Nancy, à Saint-Étienne puis à la Juventus.",
        "J'ai remporté trois Ballons d'or consécutifs, de 1983 à 1985.",
        "J'ai marqué 9 buts à l'Euro 1984, remporté par la France.",
        "Après ma carrière, je suis devenu président de l'UEFA."]),
    ("Thierry Henry", ["henry", "thierry henry", "titi"], [
        "Je suis né aux Ulis, dans l'Essonne, en 1977.",
        "J'ai joué à Monaco, à la Juventus, à Arsenal puis au FC Barcelone.",
        "Je suis champion du monde 1998 et champion d'Europe 2000.",
        "Je suis le meilleur buteur de l'histoire d'Arsenal.",
        "Mon surnom est « Titi »."]),
    ("Eric Cantona", ["cantona", "eric cantona", "king eric"], [
        "Je suis né à Marseille en 1966.",
        "J'ai joué à Auxerre, à Marseille, à Leeds puis à Manchester United.",
        "Je portais le numéro 7 et je relevais mon col.",
        "J'ai donné un coup de pied à un supporter en 1995.",
        "À Manchester, on m'appelait « King Eric »."]),
    ("Ronaldinho", ["ronaldinho", "ronaldinho gaucho"], [
        "Je suis brésilien, né à Porto Alegre en 1980.",
        "J'ai joué au PSG, au FC Barcelone puis à l'AC Milan.",
        "J'ai gagné le Ballon d'or en 2005.",
        "Je suis champion du monde 2002 avec le Brésil.",
        "Mon sourire, mes dribbles et mes passes aveugles m'ont rendu célèbre."]),
    ("Zlatan Ibrahimović", ["zlatan", "ibrahimovic", "zlatan ibrahimovic"], [
        "Je suis suédois, né à Malmö en 1981.",
        "J'ai joué à l'Ajax, à la Juventus, à l'Inter, au Barça, à l'AC Milan et à Manchester United.",
        "J'ai été champion de France avec le PSG.",
        "Je suis un très grand attaquant, spécialiste des buts acrobatiques.",
        "Je parle souvent de moi à la troisième personne : « Zlatan »."]),
    ("Didier Drogba", ["drogba", "didier drogba"], [
        "Je suis né à Abidjan, en Côte d'Ivoire, en 1978.",
        "J'ai joué au Mans, à Guingamp, à Marseille puis à Chelsea.",
        "J'étais attaquant, puissant et très décisif dans les grands matchs.",
        "J'ai égalisé en finale de la Ligue des champions 2012.",
        "J'ai ensuite marqué le tir au but qui a donné la Ligue des champions à Chelsea."]),
    ("Paolo Maldini", ["maldini", "paolo maldini"], [
        "Je suis italien, né à Milan en 1968.",
        "Mon père a aussi été un grand joueur et capitaine du même club.",
        "Je jouais défenseur.",
        "J'ai passé toute ma carrière à l'AC Milan.",
        "J'ai joué plus de 900 matchs avec le Milan, avec le brassard de capitaine."]),
    ("Franz Beckenbauer", ["beckenbauer", "franz beckenbauer", "kaiser", "der kaiser"], [
        "Je suis allemand, né à Munich en 1945.",
        "J'ai joué au Bayern Munich puis aux New York Cosmos.",
        "J'étais défenseur, et je jouais en libéro.",
        "J'ai gagné la Coupe du monde 1974 comme joueur et 1990 comme entraîneur.",
        "On m'appelle « Der Kaiser », l'Empereur."]),
    ("Xavi", ["xavi", "xavi hernandez"], [
        "Je suis né à Terrassa, en Catalogne, en 1980.",
        "Je suis milieu de terrain, spécialiste de la passe.",
        "J'ai joué presque toute ma carrière au FC Barcelone.",
        "Avec l'Espagne, j'ai gagné l'Euro 2008, la Coupe du monde 2010 et l'Euro 2012.",
        "Je suis devenu ensuite entraîneur du FC Barcelone."]),
    ("Andrés Iniesta", ["iniesta", "andres iniesta"], [
        "Je suis espagnol, né en 1984.",
        "Je suis milieu de terrain et j'ai joué presque toute ma carrière au FC Barcelone.",
        "J'ai quitté l'Europe en 2018 pour jouer au Japon, à Kobe.",
        "J'ai marqué en finale de la Coupe du monde 2010.",
        "Mon but est arrivé en prolongation, contre les Pays-Bas."]),
    ("Lionel Messi", ["messi", "lionel messi", "leo messi"], [
        "Je suis né à Rosario, en Argentine, en 1987.",
        "J'ai joué au FC Barcelone, au PSG puis à l'Inter Miami.",
        "J'ai gagné huit Ballons d'or.",
        "J'ai gagné la Copa América 2021 avec l'Argentine.",
        "J'ai enfin gagné la Coupe du monde en 2022 au Qatar."]),
    ("Cristiano Ronaldo", ["cristiano ronaldo", "cristiano", "ronaldo", "cr7"], [
        "Je suis né à Funchal, sur l'île de Madère, en 1985.",
        "J'ai joué au Sporting, à Manchester United, au Real Madrid, à la Juventus puis à Al-Nassr.",
        "J'ai gagné cinq Ballons d'or.",
        "J'ai gagné la Ligue des champions cinq fois.",
        "Je porte le numéro 7 et je me fais appeler « CR7 »."]),
    ("Karim Benzema", ["benzema", "karim benzema"], [
        "Je suis né à Lyon en 1987.",
        "J'ai joué à l'Olympique lyonnais puis au Real Madrid.",
        "Je suis attaquant et j'ai porté le numéro 9.",
        "J'ai gagné la Ligue des champions 2022.",
        "J'ai gagné le Ballon d'or en 2022."]),
]
QUI_SUIS_JE_DELAI = 15   # secondes entre deux indices


@bot.tree.command(name="qui_suis_je", description="❓ Devine le joueur de foot grâce à des indices de plus en plus faciles !")
@app_commands.describe(manches="Nombre de joueurs à deviner (défaut : 3)")
async def slash_qui_suis_je(interaction: discord.Interaction, manches: app_commands.Range[int, 1, 10] = 3):
    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    scores = {}
    joueurs = random.sample(QUI_SUIS_JE, min(manches, len(QUI_SUIS_JE)))
    await interaction.response.send_message(
        f"❓ **QUI SUIS-JE ?** — {len(joueurs)} joueur(s) à deviner.\n"
        f"Un indice toutes les **{QUI_SUIS_JE_DELAI} secondes**, de plus en plus facile. Écris le nom dans le salon !\n"
        "Trouvé au 1er indice = **5 pts**, au 2e = **4 pts**... jusqu'à **1 pt** au dernier indice."
    )

    try:
        for numero, (nom, reponses, indices) in enumerate(joueurs, start=1):
            await asyncio.sleep(2)
            acceptes = {normaliser(r) for r in reponses}
            gagnant = None
            affiches = []
            loop = asyncio.get_running_loop()
            msg = None

            for i, indice in enumerate(indices, start=1):
                affiches.append(f"**{i}.** {indice}")
                embed = discord.Embed(
                    title=f"❓ Joueur {numero}/{len(joueurs)} — Indice {i}/{len(indices)}",
                    description="\n".join(affiches) + f"\n\n💰 Valeur : **{len(indices) + 1 - i} pt(s)**",
                    color=discord.Color.purple()
                )
                if msg is None:
                    msg = await channel.send(embed=embed)
                else:
                    try:
                        await msg.edit(embed=embed)
                    except discord.HTTPException:
                        msg = await channel.send(embed=embed)

                fin = loop.time() + QUI_SUIS_JE_DELAI

                def check(m):
                    return (m.channel.id == channel.id and not m.author.bot
                            and normaliser(m.content) in acceptes)

                reste = fin - loop.time()
                try:
                    trouve = await bot.wait_for("message", check=check, timeout=reste)
                    gagnant, points = trouve.author, len(indices) + 1 - i
                    try:
                        await trouve.add_reaction("✅")
                    except discord.HTTPException:
                        pass
                    break
                except asyncio.TimeoutError:
                    continue

            if gagnant:
                scores[gagnant.id] = scores.get(gagnant.id, 0) + points
                await channel.send(f"✅ {gagnant.mention} trouve **{nom}** ! **+{points} pt(s)**")
            else:
                await channel.send(f"⌛ Personne n'a trouvé. C'était **{nom}** !")
    finally:
        parties_en_cours.discard(channel.id)

    await channel.send(embed=discord.Embed(
        title="🏆 Classement — Qui suis-je ?",
        description=format_scores(scores),
        color=discord.Color.gold()
    ))


# ------------------------------------------
# 🔎 VÉRIFICATION PAR GEMINI (records et indices)
# ------------------------------------------

def _decouper_message(lignes, limite=1900):
    """Regroupe des lignes en messages de moins de `limite` caractères."""
    blocs, courant = [], ""
    for ligne in lignes:
        if courant and len(courant) + len(ligne) + 1 > limite:
            blocs.append(courant)
            courant = ""
        courant += ligne + "\n"
    if courant:
        blocs.append(courant)
    return blocs


@bot.tree.command(name="verifier_jeux", description="(Orga) Gemini vérifie les records de /chiffres et les indices de /qui_suis_je")
async def slash_verifier_jeux(interaction: discord.Interaction):
    if not is_staff(interaction.user):
        await interaction.response.send_message("⛔ Réservé aux admins et aux orgas.", ephemeral=True)
        return
    if not GEMINI_API_KEY:
        await interaction.response.send_message("❌ `GEMINI_API_KEY` n'est pas défini.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    lignes = ["🔎 **Contrôle par Gemini** *(avis indicatif : Gemini peut se tromper ou ne pas connaître les chiffres les plus récents)*", ""]

    # 1) records
    liste = [f"{i}. {lib} = {val}" for i, (lib, val) in enumerate(CHIFFRES_RECORDS)]
    prompt = (
        "Voici des records de carrière de footballeurs avec la valeur annoncée (toutes compétitions confondues sauf précision).\n"
        + "\n".join(liste) +
        "\n\nPour chacun, indique si la valeur est exacte. Réponds uniquement par un tableau JSON d'objets "
        '{"i": numéro, "statut": "ok" ou "faux" ou "incertain", "valeur_correcte": nombre ou null, "commentaire": "courte explication"}.'
    )
    try:
        data = await gemini_json(prompt, temperature=0)
        if isinstance(data, dict):
            data = data.get("records") or data.get("resultats") or []
        verifies = {int(x["i"]): x for x in data if isinstance(x, dict) and str(x.get("i", "")).lstrip("-").isdigit()}
        problemes = 0
        lignes.append("**🔢 Records de `/chiffres`**")
        for i, (lib, val) in enumerate(CHIFFRES_RECORDS):
            x = verifies.get(i)
            if not x or x.get("statut") == "ok":
                continue
            problemes += 1
            icone = "❌" if x.get("statut") == "faux" else "❔"
            corr = f" → Gemini propose **{x['valeur_correcte']}**" if x.get("valeur_correcte") is not None else ""
            lignes.append(f"{icone} {lib} = {val}{corr} — {str(x.get('commentaire', ''))[:150]}")
        lignes.append("✅ Tous les records semblent corrects." if not problemes else f"({problemes} à revoir sur {len(CHIFFRES_RECORDS)})")
    except (RuntimeError, ValueError, TypeError, KeyError) as e:
        lignes.append(f"⚠️ Contrôle des records impossible : {e}")

    # 2) indices de /qui_suis_je
    lignes.append("")
    lignes.append("**❓ Indices de `/qui_suis_je`**")
    fiches = [{"nom": nom, "indices": indices} for nom, _, indices in QUI_SUIS_JE]
    prompt = (
        "Voici des indices pour un jeu « Qui suis-je ? » sur des footballeurs. Repère les indices FAUX ou douteux.\n"
        f"{json.dumps(fiches, ensure_ascii=False)}\n\n"
        'Réponds uniquement par un tableau JSON d\'objets {"nom": "...", "indices_faux": [numéros d\'indices à partir de 1], '
        '"commentaire": "explication courte"}, UNIQUEMENT pour les joueurs où il y a un problème (tableau vide sinon).'
    )
    try:
        data = await gemini_json(prompt, temperature=0)
        if isinstance(data, dict):
            data = data.get("problemes") or data.get("resultats") or []
        data = [x for x in data if isinstance(x, dict) and x.get("indices_faux")]
        if not data:
            lignes.append("✅ Aucun indice douteux repéré.")
        for x in data:
            lignes.append(f"❌ **{x.get('nom')}** — indice(s) {x.get('indices_faux')} : {str(x.get('commentaire', ''))[:200]}")
    except (RuntimeError, ValueError, TypeError, KeyError) as e:
        lignes.append(f"⚠️ Contrôle des indices impossible : {e}")

    blocs = _decouper_message(lignes)
    for bloc in blocs:
        await interaction.followup.send(bloc, ephemeral=True)


bot.run(TOKEN)
