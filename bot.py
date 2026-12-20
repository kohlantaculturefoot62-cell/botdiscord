import os
import io
import json
import random
import asyncio
import datetime
import unicodedata
import difflib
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
        self.add_view(JeuxReglesView())
        self.add_view(CodenamesPanel())
        self.add_view(CodenamesJouerView())
        self.add_view(SqtIndicesView())
        self.add_view(SqtResolutionView())
        self.add_view(SqtDebriefView())
        self.add_view(T10PhraseView())
        self.add_view(T10NoterView())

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
        await codenames_reprendre(self)
        await sqt_reprendre(self)
        await top10_reprendre(self)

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
# /top10 : épreuve réservée aux orgas (cachée)
# /squaretwist : jeu coopératif · /regles : règles d'un jeu · /arreter_jeu : arrête la partie en cours
# ==========================================================

# Salons où une partie est déjà en cours (évite les parties qui se chevauchent)
parties_en_cours = set()
# salon -> (tâche asyncio de la partie, id du lanceur) : permet de l'arrêter avec /arreter_jeu
parties_taches = {}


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
    parties_taches[interaction.channel.id] = (asyncio.current_task(), interaction.user.id)
    return True


# ------------------------------------------
# 🎮 /jeux et /regles : la liste des jeux + les règles de chacun (menu déroulant)
# ------------------------------------------
JEUX_REGLES = {
    "totem": ("🗿 Totem maudit",
        "Un **nombre secret** est caché entre 1 et le maximum choisi (100 par défaut).\n"
        "• Tape simplement un nombre dans le salon : je réponds **plus haut** ⬆️ ou **plus bas** ⬇️.\n"
        "• Vous avez **90 secondes**.\n"
        "• Le **premier à trouver** le nombre gagne (l'immunité, dans le jeu du camp) 🔥."),
    "qui_a_dit": ("🕵️ Qui a dit ça ?",
        "Je pioche une **phrase écrite sur le serveur** et tu dois deviner **qui l'a écrite**.\n"
        "• Vote avec les **boutons** (les candidats et les éliminés sont proposés).\n"
        "• 3 manches par défaut, **30 s** pour voter à chaque fois (réglable).\n"
        "• **1 point** par bonne réponse. Les phrases ne se répètent jamais.\n"
        "• `/qui_a_dit_spectateurs` : même jeu avec les salons que les spectateurs voient (à lancer dans un salon des spectateurs)."),
    "rapidite": ("⚡ Rapidité",
        "Un bouton gris apparaît : il devient **vert** au bout d'un délai aléatoire.\n"
        "• Clique dessus **le plus vite possible** une fois vert (avant, ça ne compte pas).\n"
        "• Le plus rapide gagne la manche (**1 point**) et son temps en millisecondes est affiché.\n"
        "• 3 manches par défaut."),
    "anagramme": ("🔤 Anagramme",
        "Je mélange les lettres d'un mot : **remets-les dans l'ordre**.\n"
        "• Écris ta réponse directement dans le salon, **20 secondes** par mot.\n"
        "• Le premier à écrire le bon mot gagne **1 point**. 5 mots par défaut."),
    "duel": ("⚔️ Duel",
        "**Pierre – Feuille – Machette** entre deux joueurs : `/duel adversaire:@quelqu'un`.\n"
        "• Chacun choisit son arme **en secret** (60 secondes).\n"
        "• 🪨 Pierre bat 🔪 Machette · 🔪 Machette bat 🍃 Feuille · 🍃 Feuille bat 🪨 Pierre.\n"
        "• Même arme = égalité, on relance."),
    "echelle": ("🪜 Échelle de mots (foot)",
        "Passe d'un **mot de départ** à un **mot d'arrivée** (par exemple d'un joueur à un autre) en **changeant une seule lettre à chaque étape**.\n"
        "• Clique sur **Proposer** et écris tes mots d'étape dans l'ordre. Chaque étape doit être un **vrai mot** (ou un nom de joueur connu) ; je vérifie.\n"
        "• Les mots peuvent avoir n'importe quelle longueur tant qu'on garde la même longueur d'une étape à l'autre.\n"
        "• Premier à réussir : **+2 pts**, **+3 pts** avec la chaîne la plus courte possible ⭐.\n"
        "• `theme:joueurs` (défis vérifiés d'avance) ou `theme:mots`."),
    "chiffres": ("🔢 Le compte est bon (foot)",
        "Je te donne un **record de joueur** (ex. « le nombre de matchs de Xavi au Barça ») **sans le nombre** : devine-le !\n"
        "• Tu as **6 nombres** : forme ta réponse avec **+ − × ÷** et des parenthèses, chaque nombre **une seule fois au maximum**, résultats intermédiaires **entiers et positifs**.\n"
        "• Écris ton calcul **directement dans le salon**, par exemple `(100+25)*6-8`. **Une seule réponse par personne** : ton premier calcul valide est définitif et je supprime ton message.\n"
        "• Bon nombre : **10 pts** pour le premier. Sinon **le calcul le plus proche gagne**, même s'il est loin : **7 pts** (à 5 près) ou **5 pts**.\n"
        "• À la fin de chaque manche, je montre **la réponse et les calculs de tous**, puis un bouton **Manche suivante** (lanceur ou orga) lance la suite."),
    "lettres": ("🔠 Des lettres (foot)",
        "Je tire **10 lettres** : trouve le **mot le plus long** avec.\n"
        "• Chaque lettre ne sert qu'autant de fois qu'elle est tirée. **Écris ton mot directement dans le salon** : je le vérifie tout de suite (et je le cache aux autres). Tu peux en proposer plusieurs.\n"
        "• Un mot inexistant est refusé aussitôt, tu peux réessayer. Le plus long mot valide gagne autant de points que de lettres, **×2 à partir de 9 lettres**.\n"
        "• 3 manches, 60 secondes par défaut."),
    "pendu_foot": ("🎩 Pendu du foot",
        "Un **joueur, club, stade ou terme de foot** est caché : propose des **lettres** ou le **mot entier** dans le salon.\n"
        "• Un nombre limité d'**erreurs** est autorisé. Un mot entier raté **ne coûte pas** de vie.\n"
        "• Celui qui trouve le mot (dernière lettre ou mot entier) gagne **2 pts**."),
    "qui_suis_je": ("❓ Qui suis-je ? (foot)",
        "Je donne des **indices sur un joueur**, de plus en plus faciles, à intervalles réguliers. Écris son **nom** dans le salon !\n"
        "• Trouvé au 1er indice = **5 pts**, au 2e = **4 pts**… jusqu'à **1 pt** au dernier indice."),
    "top5": ("5️⃣ Top 5 à l'aveugle (foot)",
        "Je donne une **stat** (ex. « les joueurs avec le plus de matchs à Liverpool »). Tu reçois **5 joueurs, un après l'autre**, dans un ordre mélangé : ils ne sont **pas forcément le top 5** de la stat (ils peuvent être pris n'importe où dans le classement). Tu dois les classer de **n°1 (le plus haut sur la stat) à n°5 (le plus bas)**.\n"
        "• Clique sur **Jouer cette manche** : ta feuille s'ouvre **en privé**. **Ton choix est définitif**, impossible de revenir en arrière. Le dernier nom prend la dernière place libre.\n"
        "• Tout le monde joue en même temps et reçoit les noms dans le même ordre. Le lanceur (un orga) peut révéler avant la fin du temps.\n"
        "• **Tout bon : 10 pts** · 2 erreurs : 7 pts · 3 erreurs : 5 pts · 4 erreurs : 3 pts · 5 erreurs : 0 pt. Classement pas fini à temps = 0 pt.\n"
        "• Stats anciennes et vérifiées uniquement. 3 manches, 120 secondes par défaut. Lancé par un orga."),
    "devine": ("🕵️ Devine le joueur (orgas)",
        "Je raconte la **carrière d'un joueur de foot de façon détournée**, en **4 indices** donnés **un par un**.\n"
        "• Clique sur **🙋 Je participe**, puis sur **✍️ Répondre** (réponse privée) ou **⏭️ Passer** à chaque indice. **Une fois validée, ta réponse est définitive.**\n"
        "• Tu as **15 s** par indice (réglable) ; si tout le monde a répondu ou passé, on passe tout de suite au suivant.\n"
        "• Trouvé à l'indice 1 : **5 pts** · indice 2 : **3 pts** · indice 3 : **2 pts** · indice 4 : **1 pt**.\n"
        "• Le nom de famille ou un surnom connu suffit, les petites fautes sont tolérées."),
    "squaretwist": ("🔲 Squaretwist (coopératif)",
        "**Jeu coopératif** : toute l'équipe cherche à retrouver, grâce aux indices, la **place** et l'**orientation** des cartes du carré de chaque joueur. **Un seul score d'équipe.**\n\n"
        "**Les indices** — Chaque joueur a un carré de **4 cartes** (2×2) avec un **mot sur chaque côté** de chaque carte, plus une **5ᵉ carte en trop**. "
        "Sur chacune des **4 faces extérieures** du carré (haut, droite, bas, gauche) se trouvent **2 mots**. "
        "Il écrit **un indice par face** : il doit faire penser **aux deux mots de cette face à la fois** et ne peut pas être un mot des cartes. "
        "Chaque indice se **valide** et se **dévalide** à tout moment. La manche démarre quand tout le monde a validé ses 4 indices.\n\n"
        "**La résolution** — À tour de rôle, on résout le carré d'un joueur (l'**auteur**, qui ne touche à rien). Les cartes sont mélangées : 4 dans le carré, 1 sur le côté, 1 emplacement vide. Les solveurs ne voient que les 4 indices autour du carré : à eux de retrouver quelles cartes, où, et dans quel sens.\n"
        "• 🔄 Le **maître des rotations** tourne les cartes (↺ ↻) et pivote tout le carré.\n"
        "• 🧩 Le **maître des positions** déplace les cartes : il clique une carte puis un emplacement, les deux cartes s'échangent (ou la carte va dans l'emplacement vide).\n"
        "• ✅ Le **maître de la validation** valide le carré.\n"
        "Chacun ouvre ses commandes avec le bouton **Mes commandes** (privé) ; tout le monde voit les actions en direct. Les 3 rôles **tournent** d'un carré à l'autre. "
        "À 3 joueurs un solveur cumule 2 rôles ; à 2 joueurs le seul solveur cumule les 3. L'**hôte** peut reprendre la main à tout moment (bouton 🙋) puis la redonner.\n"
        "Après validation, chaque carte est 🟩 (bonne place **et** bonne rotation) ou 🟧, puis c'est le **débrief**.\n\n"
        "**Les points** — chaque carte verte rapporte **1 point** à l'équipe (4 max par carré).\n"
        "**Fin** — quand chaque carré a été résolu. Seuls l'auteur et l'hôte passent au carré suivant. **2 à 10 joueurs**, celui qui lance choisit qui joue."),
}


class JeuxReglesSelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label=nom.split(" ", 1)[1][:100], value=cle, emoji=nom.split(" ", 1)[0])
                   for cle, (nom, _) in JEUX_REGLES.items()]
        super().__init__(placeholder="📖 Voir les règles d'un jeu…", options=options, custom_id="jeux:regles", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=jeux_regles_embed(self.values[0]), ephemeral=True)


class JeuxReglesView(View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(JeuxReglesSelect())


def jeux_regles_embed(cle):
    nom, texte = JEUX_REGLES[cle]
    return discord.Embed(title=f"📖 Règles — {nom}", description=texte[:4000], color=discord.Color.orange())


@bot.tree.command(name="jeux", description="Affiche la liste des mini-jeux disponibles (et leurs règles)")
async def slash_jeux(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🎮 Mini-jeux du camp",
        description=(
            "**Classiques**\n"
            "🗿 `/totem` — Devine le nombre secret avant les autres\n"
            "🕵️ `/qui_a_dit` — Qui a dit cette phrase ? (citations tirées des salons)\n"
            "👁️ `/qui_a_dit_spectateurs` — Idem, mais avec les salons secrets (réservé aux spectateurs)\n"
            "⚡ `/rapidite` — Le plus rapide à cliquer gagne\n"
            "🔤 `/anagramme` — Remets les lettres dans l'ordre\n"
            "⚔️ `/duel` — Pierre-Feuille-Machette contre un autre joueur\n\n"
            "**⚽ Spécial foot**\n"
            "🪜 `/echelle` — Passe d'un joueur à un autre en changeant une lettre à la fois\n"
            "🔢 `/chiffres` — Le compte est bon : devine le record d'un joueur\n"
            "🔠 `/lettres` — Le mot le plus long avec 10 lettres tirées au sort\n"
            "🎩 `/pendu_foot` — Pendu : joueurs, clubs, stades, termes de foot\n"
            "❓ `/qui_suis_je` — Devine le joueur grâce aux indices\n"
            "5️⃣ `/top5` — Top 5 à l'aveugle (orgas) : classe 5 joueurs donnés un par un, sans retour en arrière\n"
            "🕵️ `/devine` — Devine le joueur (orgas) : sa carrière racontée de travers, 4 indices\n\n"
            "**🤝 Coopératif**\n"
            "🔲 `/squaretwist` — Retrouvez ensemble la place et l'orientation des cartes grâce aux indices (2 à 10 joueurs, celui qui lance choisit qui joue)\n\n"
            "🛑 `/arreter_jeu` — Arrête la partie en cours dans ce salon (lanceur ou orga)\n"
            "📖 `/regles` — Les règles d'un jeu au choix"
        ),
        color=discord.Color.orange()
    )
    embed.set_footer(text="📖 Choisis un jeu dans le menu ci-dessous pour lire ses règles.")
    await interaction.response.send_message(embed=embed, view=JeuxReglesView())


@bot.tree.command(name="regles", description="📖 Affiche les règles d'un mini-jeu")
@app_commands.describe(jeu="Le jeu dont tu veux connaître les règles")
@app_commands.choices(jeu=[app_commands.Choice(name=nom, value=cle) for cle, (nom, _) in JEUX_REGLES.items()])
async def slash_regles(interaction: discord.Interaction, jeu: app_commands.Choice[str]):
    cle = jeu.value if hasattr(jeu, "value") else jeu
    if cle not in JEUX_REGLES:
        await interaction.response.send_message("❌ Jeu inconnu.", ephemeral=True)
        return
    await interaction.response.send_message(embed=jeux_regles_embed(cle), ephemeral=True)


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
    # --- Barça / Real ---
    ("le nombre de matchs de Xavi avec le FC Barcelone", 767),
    ("le nombre de matchs de Lionel Messi avec le FC Barcelone", 778),
    ("le nombre de buts de Lionel Messi avec le FC Barcelone", 672),
    ("le nombre de matchs d'Andrés Iniesta avec le FC Barcelone", 674),
    ("le nombre de matchs de Sergio Busquets avec le FC Barcelone", 722),
    ("le nombre de matchs de Carles Puyol avec le FC Barcelone", 593),
    ("le nombre de matchs de Víctor Valdés avec le FC Barcelone", 535),
    ("le nombre de buts de Lionel Messi en Liga", 474),
    ("le nombre de matchs de Lionel Messi en Liga", 520),
    ("le nombre de matchs de Xavi en Liga", 505),
    ("le nombre de matchs d'Iker Casillas avec le Real Madrid", 725),
    ("le nombre de matchs de Raúl avec le Real Madrid", 741),
    ("le nombre de buts de Raúl avec le Real Madrid", 323),
    ("le nombre de buts de Karim Benzema avec le Real Madrid", 354),
    ("le nombre de buts de Cristiano Ronaldo avec le Real Madrid", 450),
    ("le nombre de matchs de Cristiano Ronaldo avec le Real Madrid", 438),
    ("le nombre de matchs de Sergio Ramos avec le Real Madrid", 671),
    ("le nombre de matchs de Marcelo avec le Real Madrid", 546),
    ("le nombre de matchs de Roberto Carlos avec le Real Madrid", 527),
    ("le nombre de buts de Cristiano Ronaldo en Liga", 311),
    ("le nombre de buts de Raúl en Liga", 228),
    ("le nombre de buts de Telmo Zarra en Liga", 251),
    ("le nombre de buts de Hugo Sánchez en Liga", 234),
    ("le nombre de matchs d'Andoni Zubizarreta en Liga", 622),
    # --- Ligue des champions ---
    ("le nombre de buts de Cristiano Ronaldo en Ligue des champions", 140),
    ("le nombre de buts de Lionel Messi en Ligue des champions", 129),
    ("le nombre de buts de Raúl en Ligue des champions", 71),
    ("le nombre de buts de Karim Benzema en Ligue des champions", 90),
    ("le nombre de matchs de Cristiano Ronaldo en Ligue des champions", 183),
    ("le nombre de matchs d'Iker Casillas en Ligue des champions", 177),
    ("le nombre de matchs de Xavi en Ligue des champions", 151),
    ("le nombre de matchs de Ryan Giggs en Ligue des champions", 151),
    # --- Italie ---
    ("le nombre de matchs de Francesco Totti avec l'AS Roma", 786),
    ("le nombre de buts de Francesco Totti avec l'AS Roma", 307),
    ("le nombre de buts de Francesco Totti en Serie A", 250),
    ("le nombre de matchs de Francesco Totti en Serie A", 619),
    ("le nombre de matchs de Paolo Maldini avec l'AC Milan", 902),
    ("le nombre de matchs de Paolo Maldini en Serie A", 647),
    ("le nombre de matchs de Franco Baresi avec l'AC Milan", 719),
    ("le nombre de matchs de Javier Zanetti avec l'Inter", 858),
    ("le nombre de matchs de Javier Zanetti en Serie A", 615),
    ("le nombre de matchs d'Alessandro Del Piero avec la Juventus", 705),
    ("le nombre de buts d'Alessandro Del Piero avec la Juventus", 290),
    ("le nombre de matchs de Gianluigi Buffon avec la Juventus", 685),
    ("le nombre de matchs de Gianluigi Buffon en Serie A", 657),
    ("le nombre de buts de Silvio Piola en Serie A", 274),
    ("le nombre de buts de Gunnar Nordahl en Serie A", 225),
    # --- Angleterre ---
    ("le nombre de matchs de Ryan Giggs avec Manchester United", 963),
    ("le nombre de buts de Wayne Rooney avec Manchester United", 253),
    ("le nombre de matchs de Bobby Charlton avec Manchester United", 758),
    ("le nombre de buts de Bobby Charlton avec Manchester United", 249),
    ("le nombre de matchs de Paul Scholes avec Manchester United", 718),
    ("le nombre de matchs de Gary Neville avec Manchester United", 602),
    ("le nombre de buts de Thierry Henry avec Arsenal", 228),
    ("le nombre de matchs de Thierry Henry avec Arsenal", 377),
    ("le nombre de matchs de Steven Gerrard avec Liverpool", 710),
    ("le nombre de buts de Steven Gerrard avec Liverpool", 186),
    ("le nombre de matchs de Jamie Carragher avec Liverpool", 737),
    ("le nombre de buts d'Ian Rush avec Liverpool", 346),
    ("le nombre de matchs de Frank Lampard avec Chelsea", 648),
    ("le nombre de buts de Frank Lampard avec Chelsea", 211),
    ("le nombre de matchs de John Terry avec Chelsea", 717),
    ("le nombre de matchs de Petr Čech avec Chelsea", 494),
    ("le nombre de buts de Didier Drogba avec Chelsea", 164),
    ("le nombre de buts de Sergio Agüero avec Manchester City", 260),
    ("le nombre de buts de Harry Kane avec Tottenham", 280),
    ("le nombre de matchs de Harry Kane avec Tottenham", 435),
    ("le nombre de buts d'Alan Shearer en Premier League", 260),
    ("le nombre de matchs d'Alan Shearer en Premier League", 441),
    ("le nombre de buts de Wayne Rooney en Premier League", 208),
    ("le nombre de buts d'Andy Cole en Premier League", 187),
    ("le nombre de buts de Frank Lampard en Premier League", 177),
    ("le nombre de buts de Thierry Henry en Premier League", 175),
    ("le nombre de buts de Sergio Agüero en Premier League", 184),
    ("le nombre de buts de Harry Kane en Premier League", 213),
    ("le nombre de matchs de Gareth Barry en Premier League", 653),
    ("le nombre de matchs de Ryan Giggs en Premier League", 632),
    ("le nombre de matchs de Frank Lampard en Premier League", 609),
    ("le nombre de matchs de David James en Premier League", 572),
    # --- Allemagne ---
    ("le nombre de buts de Gerd Müller en Bundesliga", 365),
    ("le nombre de buts de Gerd Müller avec le Bayern Munich", 566),
    ("le nombre de buts de Robert Lewandowski en Bundesliga", 312),
    ("le nombre de buts de Klaus Fischer en Bundesliga", 268),
    ("le nombre de buts de Jupp Heynckes en Bundesliga", 220),
    ("le nombre de matchs de Karl-Heinz Körbel en Bundesliga", 602),
    ("le nombre de matchs de Manfred Kaltz en Bundesliga", 581),
    # --- France ---
    ("le nombre de buts de Delio Onnis en Ligue 1", 299),
    ("le nombre de buts de Bernard Lacombe en Ligue 1", 255),
    ("le nombre de matchs de Mickaël Landreau en Ligue 1", 618),
    ("le nombre de buts d'Edinson Cavani avec le PSG", 200),
    ("le nombre de buts de Zlatan Ibrahimović avec le PSG", 156),
    ("le nombre de buts de Kylian Mbappé avec le PSG", 256),
    ("le nombre de buts de Pauleta avec le PSG", 109),
    ("le nombre de sélections de Lilian Thuram avec l'équipe de France", 142),
    ("le nombre de sélections d'Hugo Lloris avec l'équipe de France", 145),
    # --- Sélections / Coupe du monde ---
    ("le nombre de sélections de Sergio Ramos avec l'Espagne", 180),
    ("le nombre de sélections d'Iker Casillas avec l'Espagne", 167),
    ("le nombre de sélections de Xavi avec l'Espagne", 133),
    ("le nombre de sélections de Peter Shilton avec l'Angleterre", 125),
    ("le nombre de sélections de Gianluigi Buffon avec l'Italie", 176),
    ("le nombre de sélections de Paolo Maldini avec l'Italie", 126),
    ("le nombre de sélections de Fabio Cannavaro avec l'Italie", 136),
    ("le nombre de sélections de Lothar Matthäus avec l'Allemagne", 150),
    ("le nombre de sélections de Bastian Schweinsteiger avec l'Allemagne", 121),
    ("le nombre de sélections de Cafu avec le Brésil", 142),
    ("le nombre de buts de Miroslav Klose avec l'Allemagne", 71),
    ("le nombre de buts de Pelé avec le Brésil", 77),
    ("le nombre de buts de Neymar avec le Brésil", 79),
    ("le nombre de buts d'Ali Daei avec l'Iran", 108),
    ("le nombre de buts marqués pendant la Coupe du monde 2022", 172),
    ("le nombre de buts marqués pendant la Coupe du monde 2014", 171),
    ("le nombre de buts marqués pendant la Coupe du monde 1998", 171),
    # --- Saisons de légende ---
    ("le nombre de points de Manchester City en Premier League 2017-2018", 100),
    ("le nombre de points de Liverpool en Premier League 2018-2019", 99),
    ("le nombre de points de la Juventus en Serie A 2013-2014", 102),
    ("le nombre de points du Real Madrid en Liga 2011-2012", 100),
    ("le nombre de buts du Real Madrid en Liga 2011-2012", 121),
    ("le nombre de points du FC Barcelone en Liga 2012-2013", 100),
    ("le nombre de buts de Lionel Messi toutes compétitions en 2011-2012", 73),
    ("le nombre de buts de Lionel Messi en Liga en 2011-2012", 50),
    ("le nombre de buts de Cristiano Ronaldo toutes compétitions en 2014-2015", 61),
    ("le nombre de buts de Dixie Dean en championnat d'Angleterre en 1927-1928", 60),
    ("le nombre de buts de Robert Lewandowski en Bundesliga en 2020-2021", 41),
    ("le nombre de buts de Gerd Müller en Bundesliga en 1971-1972", 40),
    ("le nombre de buts d'Erling Haaland en Premier League en 2022-2023", 36),
    ("le nombre de buts de Mohamed Salah en Premier League en 2017-2018", 32),
    ("le nombre de buts de Pelé avec Santos", 643),
]
CHIFFRES_FICHIER = os.path.join(DOSSIER_BOT, "chiffres_records.json")      # records générés par Gemini + historique des questions posées
_chif = _json_lire(CHIFFRES_FICHIER, {})
CHIFFRES_GEMINI = [tuple(r) for r in _chif.get("gemini", []) if isinstance(r, list) and len(r) == 2]
CHIFFRES_VUS = set(_chif.get("vus", []))              # libellés déjà posés (on n'y revient pas avant d'avoir tout épuisé)
CHIFFRES_THEMES = [
    "la Premier League et le football anglais", "la Liga et le football espagnol", "la Serie A et le football italien",
    "la Bundesliga et le football allemand", "la Ligue 1 et le football français", "la Ligue des champions et la Ligue Europa",
    "la Coupe du monde (joueurs, saisons, éditions)", "l'Euro et la Copa América", "le football portugais, néerlandais et belge",
    "le football sud-américain (Brésil, Argentine, Uruguay...)", "les records de saison (points, buts, victoires) de grands clubs",
    "les sélections (nombre de caps) de légendes d'équipes nationales", "les gardiens et défenseurs de légende (nombre de matchs)",
]


def chiffres_sauver():
    _json_ecrire(CHIFFRES_FICHIER, {"gemini": [list(r) for r in CHIFFRES_GEMINI], "vus": sorted(CHIFFRES_VUS)})


def chiffres_pool():
    """Toutes les questions connues (base + Gemini), sans doublon de libellé."""
    vu, pool = set(), []
    for r in list(CHIFFRES_RECORDS) + list(CHIFFRES_GEMINI):
        if r[0].lower() not in vu:
            vu.add(r[0].lower()); pool.append(r)
    return pool


def chiffres_non_vus():
    """Questions pas encore posées ; quand tout est épuisé, on remet l'historique à zéro."""
    pool = chiffres_pool()
    frais = [r for r in pool if r[0] not in CHIFFRES_VUS]
    if not frais:
        CHIFFRES_VUS.clear(); chiffres_sauver()
        frais = pool
    return frais


async def chiffres_enrichir(nb=25):
    """Demande à Gemini de nouveaux records (thème tiré au hasard) et les garde en mémoire. Renvoie le nombre ajouté."""
    if not GEMINI_API_KEY:
        return 0
    theme = random.choice(CHIFFRES_THEMES)
    deja = random.sample([r[0] for r in chiffres_pool()], min(40, len(chiffres_pool())))
    prompt = (
        f"Tu prépares un quiz de football en français. Donne-moi {nb} questions chiffrées sur le thème : {theme}.\n"
        "Chaque question est un record ou une statistique de carrière/saison/compétition TERMINÉE, dont la valeur est CERTAINE et "
        "unanimement connue (aucun joueur encore en activité, aucun chiffre approximatif ou discuté). "
        "La valeur est un entier entre 30 et 1500. Varie les joueurs, clubs, pays et époques ; mélange célébrités et profils moins connus.\n"
        "Format du libellé : « le nombre de buts de X avec Y » / « le nombre de matchs de X en Z » / « le nombre de sélections de X avec W » etc., "
        "sans point d'interrogation, qui complète « Quel est ... ? ».\n"
        "Évite ces questions déjà utilisées : " + " | ".join(deja) + "\n"
        'Réponds uniquement en JSON : [{"q": "le nombre de ...", "v": 123}, ...]'
    )
    try:
        data = await gemini_json(prompt, temperature=0.9)
    except Exception as e:
        print(f"⚠️ Gemini (chiffres) : {e}")
        return 0
    connus = {r[0].lower() for r in chiffres_pool()}
    ajoutes = 0
    for it in data if isinstance(data, list) else []:
        try:
            q, v = str(it["q"]).strip().rstrip("?").strip(), int(it["v"])
        except (KeyError, TypeError, ValueError):
            continue
        if 15 <= len(q) <= 130 and 30 <= v <= 1500 and q.lower() not in connus:
            CHIFFRES_GEMINI.append((q, v)); connus.add(q.lower()); ajoutes += 1
    if ajoutes:
        chiffres_sauver()
    return ajoutes
CHIFFRES_PETITS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10] * 2
CHIFFRES_GRANDS = [25, 50, 75, 100]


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


def chiffres_ressemble_a_un_calcul(texte: str) -> bool:
    """Vrai si le message ressemble à un calcul (chiffres + au moins un opérateur) : évite de prendre la discussion pour une réponse."""
    t = (texte or "").lower().replace(" ", "")
    return bool(re.fullmatch(r"[0-9+\-*/×÷x:()−–]+", t)) and any(c.isdigit() for c in t) and any(c in "+-*/×÷x:−–" for c in t)


class ChiffresSuivantView(View):
    """Bouton « Manche suivante » : le lanceur (ou un orga) décide quand on passe à la suite."""
    def __init__(self, lanceur_id):
        super().__init__(timeout=None)
        self.lanceur_id = lanceur_id
        self.event = asyncio.Event()

    @discord.ui.button(label="Manche suivante", emoji="➡️", style=discord.ButtonStyle.success)
    async def bouton_suivant(self, interaction: discord.Interaction, button):
        if interaction.user.id != self.lanceur_id and not is_staff(interaction.user):
            await interaction.response.send_message("⛔ Seul celui qui a lancé la partie (ou un orga) peut passer à la suivante.", ephemeral=True)
            return
        self.event.set()
        await interaction.response.edit_message(view=None)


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
    # peu de questions fraîches ? on en demande de nouvelles à Gemini avant de commencer
    if len(chiffres_non_vus()) < 40 or random.random() < 0.3:
        try:
            await asyncio.wait_for(chiffres_enrichir(), timeout=75)
        except Exception:
            pass
    await interaction.response.send_message(
        f"🔢 **LE COMPTE EST BON — SPÉCIAL FOOT** — {manches} manche(s), {temps}s chacune.\n"
        "Je te donne un **record de joueur**, mais **pas le nombre** : à toi de le deviner, puis de le former avec les 6 nombres "
        "(chacun **une seule fois** au maximum) grâce à **+ − × ÷** et des parenthèses. "
        "Les résultats intermédiaires doivent rester **entiers et positifs**.\n"
        "✍️ **Écris ton calcul directement dans le salon**, par exemple `(100+25)*6-8`. "
        "⚠️ **Une seule réponse par personne** : ton premier calcul valide est définitif, et je supprime ton message pour que personne ne copie.\n"
        "🏆 Bon nombre = **10 pts** (le premier). Si personne ne le trouve, **le calcul le plus proche gagne** : **7 pts** (à 5 près) ou **5 pts** (même s'il est loin de la réponse). "
        "À la fin de chaque manche, je montre **les calculs de tous**."
    )

    avertissement_envoye = False
    try:
        for numero in range(1, manches + 1):
            tirage = await asyncio.to_thread(chiffres_tirage, chiffres_non_vus())
            if not tirage:
                await channel.send("😕 Je n'ai pas réussi à préparer une manche. Réessaie.")
                break
            plaques, record = tirage
            CHIFFRES_VUS.add(record[0]); chiffres_sauver()
            libelle, cible = record

            await channel.send(embed=discord.Embed(
                title=f"🔢 Manche {numero}/{manches}",
                description=(f"❓ **Quel est {libelle} ?**\n"
                             "*Devine le nombre, puis forme-le avec tes 6 nombres. Écris ton calcul dans le salon !*\n\n"
                             f"🔢 Tes nombres : {'  '.join(f'**{p}**' for p in plaques)}\n\n"
                             f"⏳ **{temps} secondes** · une seule réponse par personne"),
                color=discord.Color.dark_blue()
            ))

            loop = asyncio.get_running_loop()
            debut = loop.time()
            fin = debut + temps
            reponses = {}          # user_id -> (écart, secondes, calcul, résultat)
            gagnant = None

            def check(m):
                return (m.channel.id == channel.id and not m.author.bot
                        and chiffres_ressemble_a_un_calcul(m.content))

            while gagnant is None:
                reste = fin - loop.time()
                if reste <= 0:
                    break
                try:
                    m = await bot.wait_for("message", check=check, timeout=reste)
                except asyncio.TimeoutError:
                    break
                uid = m.author.id
                deja = uid in reponses
                erreur = None
                resultat = None
                if not deja:
                    try:
                        resultat = chiffres_evaluer(m.content, plaques)
                    except CalculErreur as e:
                        erreur = str(e)

                # le message est supprimé dans tous les cas : personne ne doit pouvoir copier un calcul
                supprime = True
                try:
                    await m.delete()
                except (discord.Forbidden, discord.HTTPException):
                    supprime = False
                    if not avertissement_envoye:
                        avertissement_envoye = True
                        await channel.send("⚠️ Je ne peux pas supprimer les messages ici : donne-moi la permission **Gérer les messages** "
                                           "pour cacher les calculs des joueurs.")

                if deja:
                    await channel.send(f"⛔ {m.author.mention}, tu as déjà répondu : **une seule réponse par personne**.", delete_after=6)
                    continue
                if erreur:
                    # calcul illisible ou qui enfreint les règles : il ne compte pas, tu peux en renvoyer un
                    await channel.send(f"❌ {m.author.mention} : {erreur} *(ce message ne compte pas, renvoie un calcul)*", delete_after=10)
                    continue

                maintenant = loop.time() - debut
                expression = m.content.strip().replace("`", "'")[:60]
                reponses[uid] = (abs(resultat - cible), maintenant, expression, resultat)
                if not supprime:
                    try:
                        await m.add_reaction("🔒")
                    except discord.HTTPException:
                        pass
                else:
                    await channel.send(f"🔒 {m.author.mention} a envoyé sa réponse.", delete_after=8)
                if resultat == cible:
                    gagnant = m.author

            lignes = []
            if gagnant:
                scores[gagnant.id] = scores.get(gagnant.id, 0) + 10
                lignes.append(f"✅ {gagnant.mention} trouve le bon nombre en **{int(reponses[gagnant.id][1])} s** ! **+10 pts**")
            elif reponses:
                meilleur = min(r[0] for r in reponses.values())
                pts = 7 if meilleur <= 5 else 5                       # le plus proche gagne, même s'il est loin
                for uid, r in reponses.items():
                    if r[0] == meilleur:
                        scores[uid] = scores.get(uid, 0) + pts
                        lignes.append(f"🥈 <@{uid}> est le plus proche (à **{r[0]}**) : **+{pts} pts**")
            else:
                lignes.append("⌛ Personne n'a envoyé de calcul.")

            solution = await asyncio.to_thread(chiffres_solution, plaques, cible)
            lignes.append(f"\n🎯 La réponse était **{cible}** : {libelle} !")
            if solution:
                lignes.append(f"💡 Une solution : `{solution} = {cible}`")
            if reponses:
                lignes.append("\n**📋 Les réponses de tous :**")
                for uid, (ecart, sec, expression, resultat) in sorted(reponses.items(), key=lambda x: (x[1][0], x[1][1])):
                    marque = "🎯" if ecart == 0 else "▫️"
                    lignes.append(f"{marque} <@{uid}> : `{expression}` = **{resultat}** (écart **{ecart}**)")
            texte = "\n".join(lignes)
            if len(texte) > 4000:
                texte = texte[:3990] + "…"
            await channel.send(embed=discord.Embed(
                title=f"🧮 Résultat de la manche {numero}/{manches}",
                description=texte,
                color=discord.Color.green() if gagnant else discord.Color.orange()
            ))
            if numero < manches:                                      # bouton pour passer à la manche suivante
                vue = ChiffresSuivantView(interaction.user.id)
                msg_suivant = await channel.send("➡️ Quand tout le monde a vu les réponses, clique pour lancer la manche suivante.", view=vue)
                try:
                    await asyncio.wait_for(vue.event.wait(), timeout=300)
                except asyncio.TimeoutError:
                    try:
                        await msg_suivant.edit(view=None)
                    except discord.HTTPException:
                        pass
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
        "✍️ **Écris ton mot directement dans le salon** : je le vérifie aussitôt dans le dictionnaire et je le supprime pour que personne ne le copie. "
        "Tu peux en proposer plusieurs, seul le plus long valide compte.\n"
        "🏆 Le mot valide le plus long gagne autant de points que de lettres (**×2 à partir de 9 lettres**). "
        "Si un mot n'existe pas, je te le dis et tu peux en essayer un autre."
    )

    avertissement_envoye = False
    try:
        for numero in range(1, manches + 1):
            await asyncio.sleep(2)
            tirage = lettres_tirage()
            await channel.send(embed=discord.Embed(
                title=f"🔠 Manche {numero}/{manches}",
                description=(f"# {'  '.join(tirage)}\n\n"
                             f"✍️ **Écris ton mot directement dans le salon** (un seul mot). Je le vérifie tout de suite et je le cache aux autres. "
                             f"Tu peux en proposer plusieurs : seul le plus long valide compte.\n\n⏳ **{temps} secondes**"),
                color=discord.Color.dark_blue()
            ))

            loop = asyncio.get_running_loop()
            fin = loop.time() + temps
            mots = {}              # uid -> {mot: True (valide) / None (non vérifié, Gemini indisponible)}
            essais = {}            # uid -> nombre de mots refusés par le dictionnaire (limite anti-spam)

            def check(m):
                c = (m.content or "").strip()
                return (m.channel.id == channel.id and not m.author.bot and " " not in c
                        and 3 <= len(c) <= 20 and normaliser(c).isalpha())

            while True:
                reste = fin - loop.time()
                if reste <= 0:
                    break
                try:
                    m = await bot.wait_for("message", check=check, timeout=reste)
                except asyncio.TimeoutError:
                    break
                uid = m.author.id
                mot = normaliser(m.content.strip()).upper()
                if not lettres_possible(mot, tirage):
                    # impossible avec ces lettres : le message reste (ça peut être de la discussion), on prévient juste
                    await channel.send(f"❌ {m.author.mention} : **{mot}** ne s'écrit pas avec les lettres tirées.", delete_after=6)
                    continue
                if essais.get(uid, 0) >= 8:
                    await channel.send(f"⛔ {m.author.mention}, trop de mots refusés pour cette manche.", delete_after=6)
                    try:
                        await m.delete()
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                    continue

                # le mot est caché dans tous les cas : personne ne doit pouvoir le copier
                supprime = True
                try:
                    await m.delete()
                except (discord.Forbidden, discord.HTTPException):
                    supprime = False
                    if not avertissement_envoye:
                        avertissement_envoye = True
                        await channel.send("⚠️ Je ne peux pas supprimer les messages ici : donne-moi la permission **Gérer les messages** "
                                           "pour cacher les mots des joueurs.")

                if mot in mots.get(uid, {}):
                    await channel.send(f"♻️ {m.author.mention} : tu as déjà proposé ce mot.", delete_after=5)
                    continue
                statut = (await gemini_mots_valides([mot.lower()], connus_ok=ECHELLE_VOCAB)).get(mot.lower())
                if statut is False:
                    essais[uid] = essais.get(uid, 0) + 1
                    await channel.send(f"❌ {m.author.mention} : ce mot n'existe pas dans le dictionnaire. Essaie-en un autre !", delete_after=8)
                    continue
                mots.setdefault(uid, {})[mot] = True if statut else None
                if statut:
                    if supprime:
                        await channel.send(f"✅ {m.author.mention} a proposé un mot valide.", delete_after=6)
                else:
                    await channel.send(f"⚠️ {m.author.mention} : mot enregistré, mais je n'ai pas pu le vérifier (il sera à confirmer par un orga).", delete_after=8)
                if not supprime:
                    try:
                        await m.add_reaction("🔒")
                    except discord.HTTPException:
                        pass

            meilleurs = {}       # uid -> (mot, validité)
            for uid, ms in mots.items():
                valides = [x for x, ok in ms.items() if ok]
                non_verifies = [x for x, ok in ms.items() if ok is None]
                if valides:
                    meilleurs[uid] = (max(valides, key=len), True)
                elif non_verifies:
                    meilleurs[uid] = (max(non_verifies, key=len), None)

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


# ------------------------------------------
# 🕵️ CODENAMES FFA — BASE DE MOTS DU FOOT
# ------------------------------------------
# Tous les mots sont liés au foot (joueurs, clubs, stades, entraîneurs, compétitions, sélections, vocabulaire du jeu).
# Ajoute-en librement : séparés par des virgules, 25 caractères maximum chacun. Les doublons sont retirés automatiquement.
CODENAMES_TXT = """
Messi, Ronaldo, Neymar, Mbappé, Benzema, Griezmann, Zidane, Henry, Platini, Cantona, Pelé, Maradona, Cruyff, Beckenbauer,
Maldini, Baggio, Totti, Pirlo, Buffon, Ronaldinho, Kaká, Rivaldo, Romário, Zlatan, Drogba, Eto'o, Weah, Salah, Mané,
Haaland, Lewandowski, Kane, De Bruyne, Modrić, Kroos, Xavi, Iniesta, Busquets, Puyol, Piqué, Ramos, Casillas, Raúl, Figo,
Beckham, Rooney, Gerrard, Lampard, Scholes, Giggs, Vieira, Pirès, Trezeguet, Thuram, Desailly, Barthez, Lloris, Giroud,
Pogba, Kanté, Varane, Dembélé, Hazard, Lukaku, Courtois, Suárez, Cavani, Agüero, Tévez, Riquelme, Batistuta, Crespo,
Zanetti, Cannavaro, Nesta, Inzaghi, Vieri, Shevchenko, Nedvěd, Bergkamp, Van Basten, Gullit, Rijkaard, Koeman, Robben,
Sneijder, Van Persie, Seedorf, Kluivert, Müller, Klose, Lahm, Neuer, Ballack, Özil, Götze, Reus, Sané, Musiala,
Bellingham, Foden, Saka, Rice, Grealish, Sterling, Vardy, Shearer, Owen, Terry, Ferdinand, Kompany, Fabregas, Torres,
Villa, Morata, Pedri, Gavi, Yamal, Vinícius, Rodrygo, Valverde, Camavinga, Tchouaméni, Saliba, Rabiot, Coman, Ribéry,
Nasri, Gignac, Payet, Lacazette, Fekir, Dugarry, Djorkaeff, Karembeu, Lizarazu, Matuidi, Umtiti, Eusébio, Garrincha,
Cafu, Zico, Sócrates, Kempes, Aimar, Hagi, Stoïchkov, Yachine, Zola, Alisson, Ederson, Cancelo, Bernardo Silva,
Rúben Dias, Leão, Di María, Otamendi, Lautaro, Dybala, Osimhen, Kvaratskhelia, Son, Diego Costa, Kolo Muani,
Thiago Silva, Marquinhos, Verratti, Donnarumma, Hakimi, Ben Arfa, Ben Yedder, Mahrez, Ibrahimović, Cristiano,
Barcelone, Real Madrid, Atlético, Séville, Valence, Villarreal, Bilbao, Liverpool, Manchester United, Manchester City,
Arsenal, Chelsea, Tottenham, Newcastle, Everton, Leeds, West Ham, Juventus, Milan, Inter, Naples, Roma, Lazio,
Fiorentina, Atalanta, Bayern, Dortmund, Leverkusen, Leipzig, Schalke, Hambourg, Ajax, PSV, Feyenoord, Benfica, Porto,
Sporting, PSG, Marseille, Lyon, Monaco, Lille, Nantes, Rennes, Lens, Nice, Bordeaux, Saint-Étienne, Auxerre, Strasbourg,
Metz, Toulouse, Montpellier, Brest, Reims, Celtic, Rangers, Galatasaray, Fenerbahçe, Besiktas, Boca Juniors,
River Plate, Flamengo, Santos, Palmeiras, Corinthians, Al-Nassr, Inter Miami, Olympiakos, Anderlecht, Zenit, Shakhtar,
Camp Nou, Bernabéu, Anfield, Old Trafford, Wembley, Maracanã, San Siro, Allianz Arena, Parc des Princes, Vélodrome,
Stade de France, Emirates, Stamford Bridge, Etihad, Bombonera, Azteca, Mestalla, Metropolitano, Geoffroy-Guichard,
Bollaert, Groupama Stadium, Stade Louis-II, Pierre-Mauroy, Allianz Riviera, Roazhon Park, Villa Park, Goodison Park,
Craven Cottage, Hampden Park, Signal Iduna Park, Olympiastadion, Stadio Olimpico, Stade de la Luz, Dragão,
Amsterdam Arena,
Guardiola, Mourinho, Ancelotti, Ferguson, Wenger, Klopp, Simeone, Conte, Tuchel, Flick, Deschamps, Domenech, Jacquet,
Lippi, Capello, Sacchi, Löw, Southgate, Pochettino, Emery, Luis Enrique, Del Bosque, Scolari, Benítez, Ranieri, Bielsa,
Michels, Happel, Lemerre, Santini, Blanc,
Ligue des champions, Ligue Europa, Coupe du monde, Euro, Copa América, CAN, Ligue 1, Premier League, Liga, Serie A,
Bundesliga, Coupe de France, FA Cup, Supercoupe, Ballon d'Or, Soulier d'Or, Gant d'Or, Trophée Yachine,
Mondial des clubs, Coupe des confédérations, Jeux olympiques, Gold Cup, Ligue des nations,
France, Brésil, Argentine, Allemagne, Italie, Espagne, Angleterre, Portugal, Pays-Bas, Belgique, Croatie, Uruguay,
Maroc, Sénégal, Japon, Mexique, Danemark, Nigeria, Cameroun, Algérie, Côte d'Ivoire, Colombie, Suisse, Pologne, Écosse,
Pays de Galles, États-Unis, Corée du Sud, Les Bleus, La Roja, Seleção, Squadra Azzurra, Albiceleste, Mannschaft,
Lions, Éléphants,
Arbitre, VAR, Penalty, Corner, Coup franc, Hors-jeu, Carton jaune, Carton rouge, But, Gardien, Défenseur, Milieu,
Attaquant, Ailier, Latéral, Libéro, Capitaine, Remplaçant, Banc de touche, Tribune, Supporter, Ultra, Maillot, Crampons,
Protège-tibias, Brassard, Ballon, Filet, Poteau, Barre transversale, Tacle, Dribble, Passe, Tir, Frappe, Tête, Une-deux,
Centre, Volée, Retourné, Lob, Râteau, Madjer, Panenka, Sombrero, Ciseau, Mercato, Transfert, Prêt, Clause, Contrat,
Agent, Sélectionneur, Entraîneur, Tactique, Pressing, Contre-attaque, Possession, Défense, Bloc, Mur, Coup d'envoi,
Mi-temps, Prolongation, Tirs au but, Arrêts de jeu, Match nul, Victoire, Défaite, Classement, Championnat, Coupe, Finale,
Demi-finale, Barrage, Relégation, Promotion, Derby, Clasico, Pelouse, Vestiaire, Terrain, Rond central, Surface,
Point de penalty, Ligne de but, Touche, Sifflet, Chrono, Tunnel, Staff, Kiné, Titulaire, Doublé, Triplé, Quadruplé,
Contre son camp, Passe décisive, Parade, Arrêt, Dégagement, Relance, Faute, Simulation, Avantage, Expulsion,
Suspension, Blessure, Ligament, Pubalgie, Jonglage, Gazon, Éclairage, Hymne, Fanion, Écharpe, Banderole, Kop, Virage,
Loge, Buvette, Billet, Abonnement, Pyrotechnie, Chant, Chambrage, Cage, Ballon rond, Gamelle, Lucarne, Poteau rentrant,
Tête plongeante, Coup de tête, Pied gauche, Pied droit, Cuisse, Ailier gauche, Pointe, Numéro 10, Numéro 9, Meneur,
Sentinelle, Piston, Gardien de but, Arrière, Stoppeur, Faux 9, Buteur, Passeur, Pivot, Chevauchée, Raid,
Débordement, Appel, Croisé, Frappe lourde, Coup du chapeau, Sauvetage, Tacle glissé, Duel, Première période,
Seconde période, Temps additionnel, Poule, Huitième, Quart de finale, Match aller, Match retour,
Score, Remontada, Exploit, Classico, Clean sheet, Invincibles, Quadruple,
Centenaire, Légende, Idole, Révélation, Espoir, Pépite, Formation, Centre de formation, Académie, Recrue, Cadre,
Brassard de capitaine, Vice-capitaine, Rotation, Turnover, Calendrier, Trêve, Reprise, Préparation, Stage, Amical,
Tournoi, Qualifications, Éliminatoires, Sélection, Convocation, Sélection nationale, Équipe de France,
Bleus, Maillot extérieur, Sponsor, Équipementier, Flocage, Numéro, Capuche, Short, Chaussettes,
Chasuble, Plot, Échelle, Cerceau, Mini-but, Ballon d'entraînement, Rondo, Toro, Jeu à treize, Tennis-ballon,
Panini, Vignette, Album, UEFA, FIFA, Fédération, Ligue de football professionnel, Conseil de discipline,
Pelouse synthétique, Pelouse hybride, Goal-line, Chronomètre, Oreillette, Drapeau, Assistant, Quatrième arbitre
"""
# Joueurs et clubs un peu moins connus, de championnats variés
CODENAMES_TXT += ",\n" + """
Gourcuff, Cabaye, Ménez, Gameiro, Sissoko, Valbuena, Rothen, Pedretti, Frau, Wiltord, Dhorasoo, Malouda, Saha, Anelka, Cissé, Hoarau, Gomis, Kalou, Pauleta, Lisandro, Juninho, Chamakh, Sagna, Evra, Abidal, Clichy, Squillaci, Givet, Gallas, Sakho, Mavuba, Makélélé, Luccin, Gourvennec, Carrasso, Mandanda, Ruffier, Landreau, Coupet, Frey, Rami, Mexès, Ciani, Boumsong, Diarra, Cheyrou, Bonnart, Nilmar, Briand, Bastos, Gonalons, Lopes, Tiago, Toulalan, Källström, Pjanić, Džeko, Kolarov, Perišić, Brozović, Rakitić, Mandžukić, Kovačić, Lovren, Vida, Subašić, Mitrović, Tadić, Kostić, Jovetić, Vidić, Ivanović, Matić, Milinković, Vlahović, Zieliński, Szczęsny, Milik, Błaszczykowski, Piszczek, Glik, Bednarek, Hamšík, Škrtel, Čech, Rosický, Baroš, Koller, Šmicer, Poborský, Berbatov, Penev, Mutu, Chivu, Răducioiu, Popescu, Petrescu, Forsberg, Larsson, Ljungberg, Isak, Kulusevski, Lindelöf, Schmeichel, Laudrup, Tomasson, Bendtner, Eriksen, Højbjerg, Delaney, Riise, Solskjær, Carew, Ødegaard, Sørloth, Pukki, Litmanen, Hyypiä, Crouch, Defoe, Heskey, Carrick, Lescott, Milner, Walcott, Zaha, Wilshere, Barkley, Sturridge, Welbeck, Lallana, Henderson, Shelvey, Dyche, Pulis, Allardyce, Redknapp, Moyes, Hodgson, Pardew, Dalglish, Strachan, McCoist, McTominay, Gilmour, Keane, Given, Duff, Bale, Ramsey, Rush, Mata, Navas, Negredo, Llorente, Soldado, Callejón, Iraola, Etxeberria, Valerón, Mendieta, Helguera, Hierro, Salgado, Albelda, Aranzubia, Joaquín, Capdevila, Marchena, Parejo, Cazorla, Isco, Koke, Oyarzabal, Rodri, Zubimendi, Merino, Carvajal, Asensio, Di Natale, Toni, Gilardino, Quagliarella, Cassano, Pazzini, Balotelli, Borriello, Miccoli, Gattuso, Ambrosini, Camoranesi, Zambrotta, Grosso, Oddo, Peruzzi, Toldo, Abbiati, Handanović, Brocchi, Montella, Signori, Di Canio, Vialli, Mancini, Zenga, Tardelli, Conti, Baresi, Costacurta, Albertini, Chiesa, Barella, Tonali, Locatelli, Immobile, Insigne, Jorginho, Berardi, Zaniolo, Podolski, Schweinsteiger, Mertesacker, Hummels, Boateng, Khedira, Kießling, Schürrle, Kruse, Draxler, Brandt, Havertz, Kimmich, Gnabry, Goretzka, Füllkrug, Wirtz, Süle, Rüdiger, Hrubesch, Völler, Matthäus, Brehme, Kahn, Lehmann, Effenberg, Basler, Möller, Häßler, Sammer, Bierhoff, Ziege, Jeremies, Huntelaar, Kuyt, Van der Vaart, Babel, Strootman, Wijnaldum, De Jong, Gakpo, Dumfries, Bergwijn, Weghorst, Depay, Blind, De Vrij, Stekelenburg, Witsel, Fellaini, Vertonghen, Alderweireld, Mertens, Carrasco, Origi, Batshuayi, Benteke, Tielemans, Doku, Trossard, Deco, Rui Costa, Nuno Gomes, Simão, Nani, Quaresma, Moutinho, Meireles, Postiga, Bruno Alves, Carvalho, Pepe, Coentrão, Éder, Renato Sanches, João Félix, Neves, Palhinha, Vitinha, Forlán, Lugano, Recoba, Francescoli, Godín, Giménez, Bentancur, Chilavert, Higuita, Valderrama, Asprilla, Falcao, James, Cuadrado, Zapata, Ospina, Mascherano, Saviola, Palermo, Verón, Ortega, Redondo, Ayala, Heinze, Milito, Cambiasso, Lavezzi, Higuaín, Mac Allister, Paredes, Julián Álvarez, Garnacho, Zamorano, Vidal, Bravo, Medel, Aránguiz, Valdivia, Suazo, Robinho, Adriano, Elano, Gilberto Silva, Kléberson, Denílson, Edmundo, Careca, Bebeto, Dunga, Taffarel, Aldair, Mazinho, Zé Roberto, Lúcio, Maicon, Dani Alves, Marcelo, Fred, Hulk, Oscar, Willian, Fernandinho, Paulinho, Firmino, Richarlison, Raphinha, Antony, Paquetá, Casemiro, Fabinho, Militão, Bremer, Endrick, Kanu, Okocha, Yobo, Mikel, Song, Mboma, Milla, Geremi, Zokora, Gervinho, Kanouté, Diouf, Camara, Bouba Diop, Koulibaly, Gueye, Ziyech, Amrabat, Boufal, En-Nesyri, Bounou, Hadji, Belhadj, Slimani, Bennacer, Brahimi, Feghouli, Bounedjah, Aboutrika, Zaki, Elneny, Marmoush, Iheanacho, Lookman, Chukwueze, Ndidi, Partey, Ayew, Essien, Muntari, Appiah, Kudus, Park, Hwang, Kagawa, Honda, Nakata, Nakamura, Endo, Minamino, Mitoma, Kubo, Tomiyasu, Cahill, Kewell, Viduka, Schwarzer, Bresciano, Dempsey, Donovan, Pulisic, McKennie, Reyna, Chicharito, Márquez, Ochoa, Guardado, Hugo Sánchez, Borgetti,
Sochaux, Guingamp, Angers, Le Havre, Caen, Lorient, Clermont, Ajaccio, Bastia, Sedan, Valenciennes, Troyes, Dijon, Amiens, Nîmes, Châteauroux, Gueugnon, Istres, Créteil, Niort, Quevilly, Red Star, Laval, Grenoble, Pau, Rodez, Annecy, Paris FC, Concarneau, Épinal, Cannes, Martigues, Burnley, Brentford, Fulham, Wigan, Stoke, Hull, Swansea, Cardiff, Watford, Norwich, Ipswich, Reading, Southampton, Bournemouth, Brighton, Crystal Palace, Wolverhampton, Sunderland, Middlesbrough, Blackburn, Bolton, Derby, Nottingham Forest, Leicester, Sheffield Wednesday, Barnsley, Millwall, Huddersfield, Luton, Wrexham, Portsmouth, Charlton, Oxford, Bristol City, Coventry, Birmingham, West Brom, Cagliari, Udinese, Sampdoria, Genoa, Torino, Bologne, Parme, Empoli, Lecce, Vérone, Sassuolo, Palerme, Catane, Chievo, Brescia, Pérouse, Cesena, Spezia, Salernitana, Monza, Cremonese, Venise, Bari, Getafe, Osasuna, Celta, Betis, Alavés, Levante, Eibar, Majorque, Gérone, Espanyol, Deportivo, Grenade, Almería, Elche, Rayo, Valladolid, Las Palmas, Cadix, Saragosse, Málaga, Sporting Gijón, Oviedo, Huesca, Leganés, Numancia, Tenerife, Racing Santander, Mayence, Fribourg, Wolfsburg, Augsbourg, Cologne, Stuttgart, Hoffenheim, Brême, Gladbach, Bochum, Union Berlin, Hertha, Francfort, Nuremberg, Kaiserslautern, Düsseldorf, Darmstadt, Heidenheim, Paderborn, Ingolstadt, Karlsruhe, Fürth, Sankt Pauli, Rostock, Brunswick, Bielefeld, Utrecht, Twente, AZ Alkmaar, Vitesse, Heerenveen, Groningue, Willem II, Sparta Rotterdam, Braga, Guimarães, Boavista, Belenenses, Estoril, Famalicão, Rio Ave, Gand, Bruges, Genk, Standard, Charleroi, Malines, Lokeren, Courtrai, Louvain, Hearts, Hibernian, Aberdeen, Dundee, Kilmarnock, Sparta Prague, Slavia Prague, Viktoria Plzeň, Legia, Lech Poznań, Wisła Cracovie, Dinamo Zagreb, Hajduk, Rijeka, Étoile Rouge, Partizan, Steaua, Dinamo Bucarest, Ludogorets, CSKA Sofia, Levski, Bâle, Young Boys, Zurich, Servette, Salzbourg, Rapid Vienne, Sturm Graz, Malmö, Copenhague, Brøndby, Rosenborg, Molde, AIK, Djurgården, Ferencváros, Maccabi Tel-Aviv, AEK Athènes, PAOK, Panathinaïkos, Trabzonspor, Başakşehir, Spartak Moscou, Lokomotiv, Dynamo Kiev, Dnipro, BATE Borisov, Qarabağ, Apoel, Sheriff, Astana, Seattle, LAFC, Toronto, Atlanta, Cruz Azul, Pumas, Tigres, Monterrey, Chivas, Toluca, Pachuca, Independiente, Racing Club, San Lorenzo, Estudiantes, Vélez, Lanús, Newell's, Rosario Central, Peñarol, Nacional, Colo-Colo, Gremio, Cruzeiro, Botafogo, Vasco, Fluminense, Internacional, Atlético Mineiro, São Paulo, Athletico, Bahia, Fortaleza, LDU Quito, Olimpia, Cerro Porteño, Alianza Lima, Millonarios, Urawa, Kashima, Al-Hilal, Al-Ahly, Zamalek, Espérance, Wydad, Raja Casablanca, Mamelodi Sundowns, TP Mazembe, Kaizer Chiefs, Orlando Pirates, Al-Ittihad, Al-Sadd, Jeonbuk, Ulsan, Persepolis, Esteghlal, Melbourne Victory,
Riazor, San Mamés, Anoeta, Balaídos, El Sadar, Delle Alpi, Marassi, Artemio Franchi, San Paolo, Ennio Tardini, Dall'Ara, Bentegodi, Ibrox, Celtic Park, Pittodrie, Tynecastle, Hillsborough, Elland Road, St James' Park, Turf Moor, Carrow Road, Molineux, The Hawthorns, Selhurst Park, Loftus Road, Upton Park, Highbury, White Hart Lane, Ewood Park, Bramall Lane, Vicarage Road, Fratton Park, Stade Gerland, Parc Lescure, Stade de la Beaujoire, Stade Marcel-Picot, Stade Bonal, La Meinau, Stade Vélodrome, Stade Océane, Stade du Hainaut
"""


def _codenames_construire_base():
    base, vus = [], set()
    for brut in CODENAMES_TXT.replace("\n", " ").split(","):
        mot = " ".join(brut.split())
        cle = normaliser(mot)
        if mot and cle not in vus and len(mot) <= 25:
            vus.add(cle)
            base.append(mot)
    return base


CODENAMES_BASE = _codenames_construire_base()
# mots trop généraux ou sans rapport avec le foot : jamais dans les grilles
CODENAMES_INTERDITS = set(['Conseil de discipline', 'Abonnement', 'Album', 'Appel', 'Cage', 'Cerceau', 'Chambrage', 'Chevauchée', 'Éclairage', 'Échelle', 'Jeu à treize', 'Mini-but', 'Raid', 'Sentinelle', 'Râteau', 'Sauvetage', 'Vignette', 'Cuisse', 'Capuche', 'Grenade', 'Gamelle', 'Piston', 'Plot', 'Stage', 'Centenaire', 'Surface', 'Cadre', 'Clause', 'Ligament', 'Bloc', 'Billet', 'Buvette', 'Calendrier', 'Pépite', 'Short', 'Loge', 'Passeur', 'Pivot', 'Convocation', 'Fanion', 'Idole', 'Numéro', 'Légende', 'Turnover', 'Rotation', 'Sponsor', 'Formation', 'Score', 'Tennis-ballon', 'Pyrotechnie', 'Contrat', 'Trêve', 'Chrono', 'Fédération', 'Équipementier', 'Tunnel'])
CODENAMES_BASE = [m for m in CODENAMES_BASE if m not in CODENAMES_INTERDITS]
CODENAMES_UTILISES_FICHIER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codenames_mots_utilises.json")


def codenames_tirer_grilles(nb_grilles: int) -> list:
    """Tire `nb_grilles` grilles de 16 mots. Les mots ne se répètent pas dans une partie, ni d'une partie à l'autre
    (la mémoire est vidée quand il ne reste plus assez de mots neufs). Renvoie une liste de (mots, couleurs)."""
    try:
        with open(CODENAMES_UTILISES_FICHIER, "r", encoding="utf-8") as f:
            utilises = set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        utilises = set()
    besoin = nb_grilles * 16
    neufs = [m for m in CODENAMES_BASE if normaliser(m) not in utilises]
    if len(neufs) < min(besoin, len(CODENAMES_BASE)):
        utilises, neufs = set(), list(CODENAMES_BASE)          # on repart de zéro
    random.shuffle(neufs)
    reserve = list(neufs)
    autres = [m for m in CODENAMES_BASE if m not in set(neufs)]
    random.shuffle(autres)
    reserve += autres                                           # si vraiment trop de joueurs : on complète avec des mots déjà vus
    grilles = []
    pos = 0
    for _ in range(nb_grilles):
        mots = reserve[pos:pos + 16]
        pos += 16
        if len(mots) < 16:                                      # base épuisée (énorme partie) : on pioche au hasard
            mots = random.sample(CODENAMES_BASE, 16)
        couleurs = ["O"] * 8 + ["B"] * 5 + ["N"] * 3
        random.shuffle(couleurs)
        grilles.append((mots, couleurs))
        utilises.update(normaliser(m) for m in mots)
    try:
        tmp = CODENAMES_UTILISES_FICHIER + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(utilises), f, ensure_ascii=False)
        os.replace(tmp, CODENAMES_UTILISES_FICHIER)
    except OSError as e:
        print(f"⚠️ Impossible de mémoriser les mots utilisés : {e}")
    return grilles




# ==========================================================
# 👥 CHOIX DES JOUEURS PAR LE LANCEUR (partagé par plusieurs jeux)
# ==========================================================
class JoueursSelect(discord.ui.UserSelect):
    def __init__(self, vue):
        super().__init__(placeholder="👥 Choisir les joueurs (remplace la liste)", min_values=0, max_values=25, row=0)
        self.vue = vue

    async def callback(self, interaction: discord.Interaction):
        membres = []
        for u in self.values:
            m = interaction.guild.get_member(u.id) if interaction.guild else None
            m = m or (u if hasattr(u, "guild_permissions") else None)
            if m is not None and not m.bot:
                membres.append(m)
        self.vue.selection = membres
        await interaction.response.edit_message(content=self.vue.texte(), view=self.vue)


class JoueursChoixView(View):
    """Panneau privé du lanceur : il choisit qui joue, puis lance."""
    def __init__(self, lanceur_id, titre, prefill, role_membres, minj, maxj):
        super().__init__(timeout=600)
        self.lanceur_id = lanceur_id
        self.titre = titre
        self.selection = list(prefill)
        self.role_membres = list(role_membres)
        self.minj, self.maxj = minj, maxj
        self.lance = False
        self.event = asyncio.Event()
        self.add_item(JoueursSelect(self))
        if not self.role_membres:                      # pas de rôle donné : pas de raccourci, le lanceur choisit lui-même
            self.remove_item(self.bouton_role)

    def texte(self) -> str:
        noms = ", ".join(m.display_name for m in self.selection) or "*personne*"
        bornes = f"{self.minj} à {self.maxj}" if self.maxj else f"au moins {self.minj}"
        return (f"{self.titre}\n"
                f"**Qui joue ?** Aucun joueur n'est choisi d'avance : sélectionne **toi-même** les joueurs dans le menu (ça remplace la liste), puis clique sur **Lancer**.\n"
                f"👥 **{len(self.selection)} joueur(s)** ({bornes}) : {noms}")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.lanceur_id:
            await interaction.response.send_message("⛔ Seul celui qui a lancé le jeu choisit les joueurs.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        self.event.set()

    @discord.ui.button(label="Tout le rôle", emoji="👥", style=discord.ButtonStyle.secondary, row=1)
    async def bouton_role(self, interaction: discord.Interaction, button):
        self.selection = list(self.role_membres)
        await interaction.response.edit_message(content=self.texte(), view=self)

    @discord.ui.button(label="Moi aussi", emoji="🙋", style=discord.ButtonStyle.secondary, row=1)
    async def bouton_moi(self, interaction: discord.Interaction, button):
        if any(m.id == interaction.user.id for m in self.selection):
            self.selection = [m for m in self.selection if m.id != interaction.user.id]
        else:
            self.selection.append(interaction.user)
        await interaction.response.edit_message(content=self.texte(), view=self)

    @discord.ui.button(label="Lancer", emoji="▶️", style=discord.ButtonStyle.success, row=2)
    async def bouton_lancer(self, interaction: discord.Interaction, button):
        n = len(self.selection)
        if n < self.minj or (self.maxj and n > self.maxj):
            bornes = f"entre {self.minj} et {self.maxj}" if self.maxj else f"au moins {self.minj}"
            await interaction.response.send_message(f"⛔ Il faut {bornes} joueurs (tu en as {n}).", ephemeral=True)
            return
        self.lance = True
        self.stop()
        self.event.set()
        await interaction.response.edit_message(content=f"✅ Lancement avec **{n} joueurs**… (pour arrêter : `/arreter_jeu`)", view=None)

    @discord.ui.button(label="Annuler", emoji="❌", style=discord.ButtonStyle.danger, row=2)
    async def bouton_annuler(self, interaction: discord.Interaction, button):
        self.stop()
        self.event.set()
        await interaction.response.edit_message(content="❌ Lancement annulé.", view=None)


async def jeu_choisir_joueurs(interaction, titre, prefill, role_membres, minj, maxj=None):
    """Affiche au lanceur (message privé) le choix des joueurs. Renvoie la liste des membres, ou None (annulé / temps écoulé).
    La réponse à l'interaction est utilisée ici : le jeu ne doit plus appeler interaction.response ensuite."""
    vue = JoueursChoixView(interaction.user.id, titre, prefill, role_membres, minj, maxj)
    await interaction.response.send_message(vue.texte(), view=vue, ephemeral=True)
    await vue.event.wait()
    if not vue.lance:
        return None
    return list(vue.selection)


# ==========================================================
# 🕵️ CODENAMES FFA — ⚽ spécial foot (réservé aux orgas, commande cachée)
# ==========================================================
import time

JEU_MALUS_RETARD = 2            # points retirés à chaque joueur qui dépasse le temps (la partie, elle, ne passe JAMAIS à la suite sans lui)


async def jeu_attendre_strict(evt, fin, unite, manquants, avertir, penaliser, relancer):
    """Attend `evt` jusqu'à l'échéance `fin` (time.time()).
    • 1 « minute » (`unite` secondes) avant l'échéance : `avertir(manquants)` prévient les retardataires.
    • À l'échéance : `penaliser(manquants)` applique le malus… mais on N'AVANCE JAMAIS sans eux : on continue d'attendre `evt`,
      avec une relance (`relancer`) toutes les 3 minutes."""
    async def attendre(delai):
        try:
            await asyncio.wait_for(evt.wait(), timeout=max(0.0, delai))
            return True
        except asyncio.TimeoutError:
            return evt.is_set()

    reste = fin - time.time()
    if reste > unite and not evt.is_set():
        if not await attendre(reste - unite):
            m = manquants()
            if m:
                await avertir(m)
    if await attendre(fin - time.time()):
        return
    await penaliser(manquants())
    while not await attendre(3 * unite):
        m = manquants()
        if not m:
            break
        await relancer(m)


CODENAMES_UNITE = 60            # une "minute" de jeu, en secondes (modifiable pour les tests)
CODENAMES_REPRISE_MIN = 60      # après un redémarrage du bot : temps minimum redonné pour la phase en cours (secondes)
CODENAMES_FICHIER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codenames_parties.json")
CODENAMES_PARTIES = {}          # salon -> partie en cours (en mémoire, recopiée dans CODENAMES_FICHIER)
CODENAMES_EMOJI = {"O": "🟥", "B": "⬜", "N": "⬛"}
CODENAMES_NOMBRE_MAX = 8


def codenames_score_agent(oranges: int, noirs: int) -> int:
    """S_agent = 100 × 🟥 − (100 si un ⬛ a été cliqué)."""
    return 100 * oranges - (100 if noirs > 0 else 0)


def codenames_score_agent_revele(revele: dict, blanc_continue: bool = False) -> int:
    """Score d'un agent d'après l'ORDRE de ses clics. Option « blanc ne finit pas le tour » : une fois un ⬜ cliqué,
    chaque 🟥 trouvé ensuite ne rapporte plus que 50 au lieu de 100. Un ⬛ cliqué coûte toujours 100."""
    pts, blanc_vu, noir = 0, False, False
    for c in revele.values():
        if c == "O":
            pts += 50 if (blanc_continue and blanc_vu) else 100
        elif c == "B":
            blanc_vu = True
        elif c == "N":
            noir = True
    return pts - (100 if noir else 0)


def codenames_score_espion(resultats: list) -> int:
    """S_espion = 2·moyenne(S_agents) − 50·⬜/n − 200·⬛/n, arrondi au supérieur.
    `resultats` : liste de (S_agent, nb_blancs, nb_noirs), un tuple par devineur. n = nombre de devineurs."""
    n = len(resultats)
    if n == 0:
        return 0
    num = 2 * sum(r[0] for r in resultats) - 50 * sum(r[1] for r in resultats) - 200 * sum(r[2] for r in resultats)
    return -((-num) // n)       # plafond exact, sans flottants


def codenames_indice_erreur(indice: str, mots: list):
    """Vérifie un indice selon les règles du Codenames (un seul mot, pas un mot de la grille ni une partie d'un mot de la grille).
    Renvoie None si OK, sinon le message d'erreur."""
    indice = indice.strip()
    if not indice:
        return "L'indice est vide."
    if " " in indice or "\t" in indice or "\n" in indice:
        return "L'indice doit être **un seul mot**."
    if not re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿŒœ\-]+", indice):
        return "L'indice ne doit contenir que des **lettres** (pas de chiffres, de ponctuation ni d'apostrophe)."
    if len(indice) < 2:
        return "L'indice est trop court."
    ind = normaliser(indice).replace("-", "")
    for mot in mots:
        collé = re.sub(r"[\s\-'’]", "", normaliser(mot))
        morceaux = [p for p in re.split(r"[\s\-'’]+", normaliser(mot)) if p]
        if ind == collé or ind in morceaux:
            return f"L'indice ne peut pas être un mot de la grille (**{mot}**)."
        if len(ind) >= 3 and (
            (len(collé) >= 3 and (ind in collé or collé in ind))
            or any(len(p) >= 3 and (p in ind or ind in p) for p in morceaux)
        ):
            return f"L'indice ne peut pas contenir un mot de la grille, ni en faire partie (**{mot}**)."
    return None


async def codenames_gemini_indice(indice: str, mots: list):
    """Contrôle facultatif par Gemini (même racine, indice de position/lettres, etc.). None = accepté ou Gemini indisponible."""
    if not GEMINI_API_KEY:
        return None
    prompt = (
        "Tu arbitres un Codenames (jeu de société) en français sur le thème du football.\n"
        f"Mots de la grille de l'espion : {json.dumps(mots, ensure_ascii=False)}\n"
        f"Indice proposé : {json.dumps(indice, ensure_ascii=False)}\n"
        "Règles : l'indice doit être UN SEUL mot (les noms propres, y compris de joueurs ou de clubs, sont acceptés), "
        "qui fait penser au sens des mots à faire deviner. Il est REFUSÉ s'il a la même racine ou est une forme dérivée "
        "(pluriel, féminin, conjugaison, diminutif, traduction directe) d'un mot de la grille, s'il parle de la position "
        "ou des lettres d'un mot (« premier », « 3e », « commence par »…), ou si ce n'est pas un vrai mot.\n"
        "Réponds uniquement par un objet JSON {\"valide\": true ou false, \"raison\": \"courte explication en français\"}."
    )
    try:
        data = await gemini_json(prompt, temperature=0)
    except Exception as e:
        print(f"⚠️ Vérification Gemini de l'indice impossible : {e}")
        return None
    if isinstance(data, dict) and data.get("valide") is False:
        return str(data.get("raison") or "Indice refusé par l'arbitre.")[:250]
    return None


def codenames_charger_tout() -> dict:
    try:
        with open(CODENAMES_FICHIER, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def codenames_ecrire_tout(data: dict):
    try:
        tmp = CODENAMES_FICHIER + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, CODENAMES_FICHIER)
    except OSError as e:
        print(f"⚠️ Impossible de sauvegarder la partie de Codenames : {e}")


def codenames_oublier(channel_id: int):
    """Supprime la sauvegarde de la partie d'un salon (partie finie, annulée ou arrêtée)."""
    data = codenames_charger_tout()
    if data.pop(str(channel_id), None) is not None:
        codenames_ecrire_tout(data)


class CodenamesPartie:
    """État d'une partie de Codenames FFA. Recopié dans un fichier à chaque changement : elle survit à un redémarrage du bot."""
    def __init__(self, channel, joueurs, grilles, t_indice, t_grille, lanceur_id, blanc_continue=False):
        self.channel = channel
        self.blanc_continue = blanc_continue            # option : un ⬜ ne met pas fin au tour, mais les 🟥 suivants valent 50
        self.joueurs = joueurs                          # liste de membres, dans l'ordre de jeu
        self.grilles = {m.id: g for m, g in zip(joueurs, grilles)}
        self.indices = {}                               # user_id -> (mot, nombre)
        self.t_indice = t_indice
        self.t_grille = t_grille
        self.lanceur_id = lanceur_id
        self.phase = "indices"                          # "indices" puis "jeu"
        self.fin_indice = 0.0                           # échéance (time.time()) de la phase des indices
        self.espions = []                               # ids des espions ayant envoyé un indice, dans l'ordre de jeu
        self.rang = 0                                   # index (dans espions) de la grille en cours
        self.tour = None                                # CodenamesTour en cours
        self.tour_sauve = None                          # données d'un tour à reprendre après un redémarrage
        self.ouvert = True                              # phase des indices ouverte ?
        self.panel = None
        self.panel_id = None
        self.tous = asyncio.Event()
        self.verrou = set()
        self.retards_indice = set()                     # ids des joueurs qui ont dépassé le temps pour leur indice (malus déjà appliqué)
        self.totaux = {m.id: 0 for m in joueurs}

    def texte_panel(self) -> str:
        lignes = []
        for m in self.joueurs:
            lignes.append(f"{'✅' if m.id in self.indices else '⏳'} {m.display_name}")
        return (f"✍️ **Indices reçus : {len(self.indices)}/{len(self.joueurs)}**\n" + "\n".join(lignes))

    def vers_dict(self) -> dict:
        tour = None
        if self.tour is not None and not self.tour.clos:
            tour = {"fin": self.tour.fin, "jouer_id": self.tour.jouer_id, "retards": sorted(self.tour.retards),
                    "etats": {str(uid): {"revele": {str(i): c for i, c in e.revele.items()}, "fini": e.fini, "raison": e.raison}
                              for uid, e in self.tour.etats.items()}}
        elif self.tour_sauve is not None:
            tour = self.tour_sauve
        return {
            "channel": self.channel.id, "guild": getattr(getattr(self.channel, "guild", None), "id", None),
            "lanceur": self.lanceur_id, "joueurs": [m.id for m in self.joueurs],
            "grilles": {str(uid): [mots, cols] for uid, (mots, cols) in self.grilles.items()},
            "indices": {str(uid): [mot, nb] for uid, (mot, nb) in self.indices.items()},
            "t_indice": self.t_indice, "t_grille": self.t_grille, "blanc_continue": self.blanc_continue, "phase": self.phase, "fin_indice": self.fin_indice,
            "panel_id": self.panel_id, "espions": self.espions, "rang": self.rang, "retards_indice": sorted(self.retards_indice),
            "totaux": {str(uid): pts for uid, pts in self.totaux.items()}, "tour": tour,
        }

    def sauver(self):
        data = codenames_charger_tout()
        data[str(self.channel.id)] = self.vers_dict()
        codenames_ecrire_tout(data)

    @classmethod
    def depuis_dict(cls, channel, joueurs, d):
        p = cls(channel, joueurs, [d["grilles"][str(m.id)] for m in joueurs], d["t_indice"], d["t_grille"], d["lanceur"], d.get("blanc_continue", False))
        p.indices = {int(uid): (v[0], v[1]) for uid, v in d["indices"].items()}
        p.phase, p.fin_indice, p.panel_id = d["phase"], d["fin_indice"], d.get("panel_id")
        p.espions, p.rang = list(d["espions"]), d["rang"]
        p.retards_indice = set(d.get("retards_indice", []))
        p.totaux = {m.id: d["totaux"].get(str(m.id), 0) for m in joueurs}
        p.tour_sauve = d.get("tour")
        p.ouvert = (p.phase == "indices")
        if len(p.indices) >= len(joueurs):
            p.tous.set()
        return p


class CodenamesEtat:
    """Progression d'un agent sur une grille."""
    def __init__(self):
        self.revele = {}        # index de la case -> 'O' / 'B' / 'N'
        self.fini = False
        self.raison = ""

    def compte(self, c):
        return sum(1 for v in self.revele.values() if v == c)


class CodenamesTour:
    """Une grille en cours de jeu (celle d'un espion)."""
    def __init__(self, partie, espion, mots, couleurs, indice, nombre, fin):
        self.partie = partie
        self.espion = espion
        self.mots = mots
        self.couleurs = couleurs
        self.indice = indice
        self.nombre = nombre
        self.fin = fin                                  # échéance (time.time())
        self.jouer_id = None                            # id du message « Jouer cette grille »
        self.agents = [m for m in partie.joueurs if m.id != espion.id]
        self.etats = {}                                 # user_id -> CodenamesEtat
        self.retards = set()                            # ids des agents qui ont dépassé le temps (malus déjà appliqué)
        self.clos = False
        self.evt = asyncio.Event()

    def verifier_fin(self):
        if all(m.id in self.etats and self.etats[m.id].fini for m in self.agents):
            self.evt.set()

    def sauver(self):
        self.partie.sauver()


def codenames_png(mots, couleurs) -> bytes:
    """Image de la grille de l'espion : 4×4 cartes colorées (rouge / blanc / noir), un repère par couleur dans le coin."""
    CW, CH, G, MX = 250, 128, 14, 36
    W = 2 * MX + 4 * CW + 3 * G
    TOP, BAS = 96, 92
    H = TOP + 4 * CH + 3 * G + BAS
    img = Image.new("RGB", (W, H), (24, 26, 32))
    d = ImageDraw.Draw(img)
    d.text((W // 2, 38), "TA GRILLE", font=sqt_police(40), fill=(240, 240, 245), anchor="mm")
    d.text((W // 2, 74), "toi seul la vois — fais deviner les mots rouges", font=sqt_police(20), fill=(150, 154, 170), anchor="mm")
    teintes = {"O": ((214, 48, 58), (150, 24, 34), (255, 255, 255)),
               "B": ((233, 226, 206), (178, 170, 146), (40, 40, 46)),
               "N": ((34, 36, 42), (96, 98, 110), (255, 255, 255))}
    for i, mot in enumerate(mots):
        r, c = divmod(i, 4)
        x0, y0 = MX + c * (CW + G), TOP + r * (CH + G)
        fond, bord, texte = teintes[couleurs[i]]
        d.rounded_rectangle((x0 + 3, y0 + 5, x0 + CW + 3, y0 + CH + 5), 18, fill=(12, 13, 17))            # ombre
        d.rounded_rectangle((x0, y0, x0 + CW, y0 + CH), 18, fill=fond, outline=bord, width=4)
        # repère de couleur (utile aussi si on distingue mal les couleurs) : disque = rouge, anneau = blanc, croix = noir
        cx, cy = x0 + 26, y0 + 26
        if couleurs[i] == "O":
            d.ellipse((cx - 9, cy - 9, cx + 9, cy + 9), fill=(255, 255, 255))
        elif couleurs[i] == "B":
            d.ellipse((cx - 9, cy - 9, cx + 9, cy + 9), outline=(110, 104, 88), width=3)
        else:
            d.line((cx - 8, cy - 8, cx + 8, cy + 8), fill=(255, 90, 90), width=4)
            d.line((cx - 8, cy + 8, cx + 8, cy - 8), fill=(255, 90, 90), width=4)
        # mot : une ligne si possible, sinon on réduit la police puis on coupe en deux lignes
        largeur = CW - 28
        taille = 36
        lignes = [mot]
        while taille > 20 and d.textlength(mot, font=sqt_police(taille)) > largeur:
            taille -= 2
        if d.textlength(mot, font=sqt_police(taille)) > largeur and " " in mot:
            mots_ = mot.split(" ")
            meilleur = None
            for k in range(1, len(mots_)):
                a_, b_ = " ".join(mots_[:k]), " ".join(mots_[k:])
                pire = max(d.textlength(a_, font=sqt_police(26)), d.textlength(b_, font=sqt_police(26)))
                if meilleur is None or pire < meilleur[0]:
                    meilleur = (pire, [a_, b_])
            lignes, taille = meilleur[1], 26
        while taille > 12 and max(d.textlength(l, font=sqt_police(taille)) for l in lignes) > largeur:
            taille -= 1
        h = taille + 6
        y = y0 + CH // 2 + 8 - (len(lignes) - 1) * h // 2
        for k, l in enumerate(lignes):
            d.text((x0 + CW // 2, y + k * h), l, font=sqt_police(taille), fill=texte, anchor="mm")
    # légende
    y = TOP + 4 * CH + 3 * G + 40
    nb = {k: couleurs.count(k) for k in "OBN"}
    elements = [("O", f"{nb['O']} à faire deviner"), ("B", f"{nb['B']} blancs"), ("N", f"{nb['N']} noirs : à éviter absolument !")]
    largeurs = [60 + d.textlength(t, font=sqt_police(24)) for _, t in elements]
    x = (W - sum(largeurs) - 40 * (len(elements) - 1)) / 2
    for (k, t), lw in zip(elements, largeurs):
        fond, bord, _ = teintes[k]
        d.rounded_rectangle((x, y - 16, x + 44, y + 16), 7, fill=fond, outline=bord, width=3)
        d.text((x + 56, y), t, font=sqt_police(24), fill=(225, 226, 232), anchor="lm")
        x += lw + 40
    sortie = io.BytesIO()
    img.save(sortie, "PNG")
    return sortie.getvalue()


class CodenamesApercuView(View):
    """Ta grille sous forme de plateau : un bouton coloré par mot (rouge / gris / bleu avec ☠️). Les boutons ne font rien."""
    def __init__(self, mots, couleurs):
        super().__init__(timeout=600)
        styles = {"O": discord.ButtonStyle.danger, "B": discord.ButtonStyle.secondary, "N": discord.ButtonStyle.primary}
        for i, mot in enumerate(mots):
            b = Button(label=mot[:80], emoji="☠️" if couleurs[i] == "N" else None, style=styles[couleurs[i]], row=i // 4)
            b.callback = self.rien
            self.add_item(b)

    async def rien(self, interaction: discord.Interaction):
        await interaction.response.defer()


def codenames_grille_texte(mots, couleurs, revele=None) -> str:
    """Grille 4×4 en texte. Si `revele` est None : toutes les couleurs sont montrées (vue espion / résultat)."""
    lignes = []
    for r in range(4):
        cases = []
        for i in range(r * 4, r * 4 + 4):
            if revele is None or i in revele:
                cases.append(f"{CODENAMES_EMOJI[couleurs[i]]} {mots[i]}")
            else:
                cases.append(f"▫️ {mots[i]}")
        lignes.append("  ·  ".join(cases))
    return "\n".join(lignes)


# ---------- Phase 1 : les indices ----------
class CodenamesIndiceModal(discord.ui.Modal):
    indice = discord.ui.TextInput(label="Ton indice (un seul mot)", max_length=30)
    nombre = discord.ui.TextInput(label=f"Nombre de mots à faire deviner (1 à {CODENAMES_NOMBRE_MAX})", max_length=1)

    def __init__(self, partie):
        super().__init__(title="✍️ Ton indice")
        self.partie = partie

    async def on_submit(self, interaction: discord.Interaction):
        p = self.partie
        uid = interaction.user.id
        if not p.ouvert:
            await interaction.response.send_message("⏰ Le temps pour envoyer les indices est écoulé.", ephemeral=True)
            return
        if uid not in p.grilles:
            await interaction.response.send_message("⛔ Tu ne participes pas à cette partie.", ephemeral=True)
            return
        if uid in p.indices or uid in p.verrou:
            await interaction.response.send_message("⛔ Ton indice est déjà envoyé : il est **définitif**.", ephemeral=True)
            return
        mot = str(self.indice.value).strip()
        try:
            nb = int(str(self.nombre.value).strip())
        except ValueError:
            nb = 0
        if not 1 <= nb <= CODENAMES_NOMBRE_MAX:
            await interaction.response.send_message(
                f"❌ Le nombre doit être un entier entre 1 et {CODENAMES_NOMBRE_MAX}. Réessaie.", ephemeral=True)
            return
        mots, _ = p.grilles[uid]
        erreur = codenames_indice_erreur(mot, mots)
        if erreur:
            await interaction.response.send_message(f"❌ {erreur} Réessaie.", ephemeral=True)
            return

        p.verrou.add(uid)
        try:
            await interaction.response.defer(ephemeral=True)
            refus = await codenames_gemini_indice(mot, mots)
            if refus:
                await interaction.followup.send(f"❌ Indice refusé : {refus} Réessaie.", ephemeral=True)
                return
            if not p.ouvert:
                await interaction.followup.send("⏰ Le temps est écoulé, ton indice n'a pas été pris en compte.", ephemeral=True)
                return
            p.indices[uid] = (mot, nb)
        finally:
            p.verrou.discard(uid)
        p.sauver()
        await interaction.followup.send(f"✅ Indice enregistré : **{mot.upper()} — {nb}**. Il est définitif.", ephemeral=True)
        try:
            if p.panel is not None:
                await p.panel.edit(content=p.texte_panel())
        except discord.HTTPException:
            pass
        if len(p.indices) >= len(p.joueurs):
            p.tous.set()


def codenames_partie_de(interaction):
    return CODENAMES_PARTIES.get(interaction.channel.id) if interaction.channel else None


class CodenamesPanel(View):
    """Panneau persistant (survit à un redémarrage) : la partie est retrouvée grâce au salon."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Ma grille", emoji="🗂️", style=discord.ButtonStyle.primary, custom_id="codenames:grille")
    async def bouton_grille(self, interaction: discord.Interaction, button):
        p = codenames_partie_de(interaction)
        if p is None:
            await interaction.response.send_message("ℹ️ Cette partie n'existe plus.", ephemeral=True)
            return
        if interaction.user.id not in p.grilles:
            await interaction.response.send_message("⛔ Tu ne participes pas à cette partie.", ephemeral=True)
            return
        mots, couleurs = p.grilles[interaction.user.id]
        if SQT_PIL:                                         # image de la grille (Pillow) ; sinon plateau de boutons colorés
            try:
                await interaction.response.defer(ephemeral=True)
                octets = await asyncio.to_thread(codenames_png, mots, couleurs)
                embed = discord.Embed(color=discord.Color.dark_red())
                embed.set_image(url="attachment://grille.png")
                await interaction.followup.send(embed=embed, file=discord.File(io.BytesIO(octets), filename="grille.png"), ephemeral=True)
                return
            except Exception as e:
                print(f"⚠️ Image de la grille Codenames impossible : {e!r}")
                await interaction.followup.send(
                    "🗂️ **Ta grille** (toi seul la vois)\n🟥 **rouge** = à faire deviner · ⬜ **gris** = blanc · ☠️ **bleu** = NOIR (à éviter absolument !)",
                    view=CodenamesApercuView(mots, couleurs), ephemeral=True)
                return
        await interaction.response.send_message(
            "🗂️ **Ta grille** (toi seul la vois)\n"
            "🟥 **rouge** = à faire deviner (8) · ⬜ **gris** = blanc (5) · ☠️ **bleu** = NOIR (3, à éviter absolument !)",
            view=CodenamesApercuView(mots, couleurs), ephemeral=True)

    @discord.ui.button(label="Envoyer mon indice", emoji="✍️", style=discord.ButtonStyle.success, custom_id="codenames:indice")
    async def bouton_indice(self, interaction: discord.Interaction, button):
        p = codenames_partie_de(interaction)
        if p is None:
            await interaction.response.send_message("ℹ️ Cette partie n'existe plus.", ephemeral=True)
            return
        if interaction.user.id not in p.grilles:
            await interaction.response.send_message("⛔ Tu ne participes pas à cette partie.", ephemeral=True)
            return
        if not p.ouvert:
            await interaction.response.send_message("⏰ Le temps pour envoyer les indices est écoulé.", ephemeral=True)
            return
        if interaction.user.id in p.indices:
            await interaction.response.send_message("⛔ Ton indice est déjà envoyé : il est **définitif**.", ephemeral=True)
            return
        await interaction.response.send_modal(CodenamesIndiceModal(p))


# ---------- Phase 2 : les grilles jouées une par une ----------
class CodenamesGrilleView(View):
    """La grille privée (éphémère) d'un agent : 16 boutons, chaque clic est révélé tout de suite, rien qu'à lui."""
    def __init__(self, tour, agent_id):
        super().__init__(timeout=None)
        self.tour = tour
        self.agent_id = agent_id
        self.etat = tour.etats[agent_id]
        self.construire()

    def construire(self):
        self.clear_items()
        etat = self.etat
        for i, mot in enumerate(self.tour.mots):
            if i in etat.revele:
                couleur = etat.revele[i]
                style = {"O": discord.ButtonStyle.danger, "B": discord.ButtonStyle.secondary, "N": discord.ButtonStyle.primary}[couleur]
                bouton = Button(label=mot, style=style, emoji=CODENAMES_EMOJI[couleur], row=i // 4, disabled=True)
            else:
                bouton = Button(label=mot, style=discord.ButtonStyle.secondary, row=i // 4, disabled=etat.fini)
                bouton.callback = self.faire_callback(i)
            self.add_item(bouton)
        if not self.tour.partie.blanc_continue:          # option « ⬜ ne finit pas le tour » : on ne peut pas s'arrêter tout seul
            arret = Button(label="Terminer mon tour", emoji="✋", style=discord.ButtonStyle.success, row=4, disabled=etat.fini)
            arret.callback = self.terminer
            self.add_item(arret)

    def faire_callback(self, i):
        async def cb(interaction: discord.Interaction):
            await self.cliquer(interaction, i)
        return cb

    def texte(self) -> str:
        t, e = self.tour, self.etat
        o, b, n = e.compte("O"), e.compte("B"), e.compte("N")
        entete = (f"🎯 Grille de **{self.tour.espion.display_name}** — indice : **{t.indice.upper()} — {t.nombre}**\n"
                  f"Trouve **{t.nombre}** mot(s) 🟥. Chaque clic est révélé **uniquement à toi**.\n"
                  f"🟥 {o}/{t.nombre} · ⬜ {b}{'' if t.partie.blanc_continue else '/2'} · ⬛ {n}/1")
        if e.fini:
            return entete + f"\n\n🏁 **Ton tour est terminé** — {e.raison}"
        if t.partie.blanc_continue and b >= 1:
            return entete + "\n\n⚠️ Un mot blanc ! Ton tour continue, mais les 🟥 que tu trouves **à partir de maintenant ne valent plus que 50 pts** (au lieu de 100). Attention : **deux ⬜ d'affilée** et ton tour s'arrête."
        if b == 1 and not t.partie.blanc_continue:
            return entete + "\n\n⚠️ Un mot blanc ! C'est ta **seconde chance** : un deuxième blanc et ton tour s'arrête."
        return entete

    async def cliquer(self, interaction: discord.Interaction, i: int):
        t, e = self.tour, self.etat
        if t.clos or e.fini:
            await interaction.response.send_message("⏰ Cette grille est terminée pour toi.", ephemeral=True)
            return
        if i in e.revele:
            await interaction.response.defer()
            return
        couleur = t.couleurs[i]
        e.revele[i] = couleur
        if e.compte("O") >= t.nombre:
            e.fini, e.raison = True, "tu as trouvé tous les mots demandés ✅"
        elif e.compte("N") >= 1:
            e.fini, e.raison = True, "mot noir ⬛"
        elif e.compte("B") >= 2 and not t.partie.blanc_continue:
            e.fini, e.raison = True, "deux mots blancs ⬜"
        elif t.partie.blanc_continue and list(e.revele.values())[-2:] == ["B", "B"]:
            e.fini, e.raison = True, "deux mots blancs ⬜ d'affilée"
        self.construire()
        t.sauver()
        await interaction.response.edit_message(content=self.texte(), view=self)
        if e.fini:
            t.verifier_fin()

    async def terminer(self, interaction: discord.Interaction):
        t, e = self.tour, self.etat
        if t.clos or e.fini:
            await interaction.response.send_message("⏰ Cette grille est terminée pour toi.", ephemeral=True)
            return
        if t.partie.blanc_continue:
            await interaction.response.send_message("🚫 Avec cette option, tu ne peux pas t'arrêter tout seul.", ephemeral=True)
            return
        e.fini, e.raison = True, "tu t'es arrêté volontairement ✋"
        self.construire()
        t.sauver()
        await interaction.response.edit_message(content=self.texte(), view=self)
        t.verifier_fin()


class CodenamesJouerView(View):
    """Bouton « Jouer cette grille » persistant : la grille en cours est retrouvée grâce au salon."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Jouer cette grille", emoji="🎮", style=discord.ButtonStyle.success, custom_id="codenames:jouer")
    async def bouton_jouer(self, interaction: discord.Interaction, button):
        p = codenames_partie_de(interaction)
        t = p.tour if p else None
        if p is None or t is None or t.clos or getattr(interaction.message, "id", None) != t.jouer_id:
            await interaction.response.send_message("⏰ Cette grille est terminée.", ephemeral=True)
            return
        uid = interaction.user.id
        if uid == t.espion.id:
            await interaction.response.send_message("🕵️ C'est **ta** grille : tu es l'espion, tu ne peux pas la jouer.", ephemeral=True)
            return
        if uid not in p.grilles:
            await interaction.response.send_message("⛔ Tu ne participes pas à cette partie.", ephemeral=True)
            return
        if uid not in t.etats:
            t.etats[uid] = CodenamesEtat()
            t.sauver()
        vue = CodenamesGrilleView(t, uid)
        await interaction.response.send_message(vue.texte(), view=vue, ephemeral=True)


def codenames_resultat_embed(tour, resultats, score_espion, rang, total):
    """Embed public affiché une fois la grille terminée."""
    lignes = []
    for m in tour.agents:
        r = resultats.get(m.id)
        if r is None:
            lignes.append(f"💤 {m.display_name} — n'a pas joué")
        else:
            s, o, b, n = r
            lignes.append(f"{'💥' if n else '🎯'} {m.display_name} — 🟥 {o} · ⬜ {b} · ⬛ {n} → **{s}** pt(s)")
    embed = discord.Embed(
        title=f"🕵️ Grille {rang}/{total} — {tour.espion.display_name} · « {tour.indice.upper()} — {tour.nombre} »",
        description=codenames_grille_texte(tour.mots, tour.couleurs),
        color=discord.Color.orange())
    embed.add_field(name="Agents", value="\n".join(lignes) or "—", inline=False)
    embed.add_field(name="Espion", value=f"{tour.espion.display_name} : **{score_espion}** pt(s)", inline=False)
    en_retard = [m.display_name for m in tour.agents if m.id in tour.retards]
    if en_retard:
        embed.add_field(name="⏰ Hors délai", value=f"{', '.join(en_retard)} : **−{JEU_MALUS_RETARD} pts** de malus chacun", inline=False)
    return embed


async def codenames_jouer_grille(partie, espion, rang, total):
    """Joue la grille d'un espion. Si `partie.tour_sauve` existe, on reprend un tour interrompu par un redémarrage."""
    mots, couleurs = partie.grilles[espion.id]
    indice, nombre = partie.indices[espion.id]
    sauve, partie.tour_sauve = partie.tour_sauve, None
    tour = CodenamesTour(partie, espion, mots, couleurs, indice, nombre,
                         sauve["fin"] if sauve else time.time() + partie.t_grille * CODENAMES_UNITE)
    msg = None
    if sauve:
        for uid, d in sauve["etats"].items():
            e = CodenamesEtat()
            e.revele = {int(i): c for i, c in d["revele"].items()}
            e.fini, e.raison = d["fini"], d["raison"]
            tour.etats[int(uid)] = e
        tour.retards = set(sauve.get("retards", []))
        tour.jouer_id = sauve["jouer_id"]
        try:
            msg = await partie.channel.fetch_message(sauve["jouer_id"])
        except Exception:
            msg = None
    partie.tour = tour
    pings = " ".join(m.mention for m in tour.agents)
    if msg is None:
        msg = await partie.channel.send(
            f"🎯 **Grille {rang}/{total}** — espion : {espion.mention}\n"
            f"Indice : **{indice.upper()} — {nombre}**\n"
            f"{pings}\n"
            f"Agents : cliquez sur **Jouer cette grille**, la grille s'ouvre **en privé**. "
            f"Vous avez **{partie.t_grille} min** (passé ce délai : **−{JEU_MALUS_RETARD} pts**, et on vous attend quand même).",
            view=CodenamesJouerView())
        tour.jouer_id = msg.id
    else:
        await partie.channel.send(f"♻️ La grille {rang}/{total} reprend : {pings}\n"
                                  f"Indice : **{indice.upper()} — {nombre}** · clique à nouveau sur **Jouer cette grille** pour retrouver ta grille.")
        tour.fin = max(tour.fin, time.time() + CODENAMES_REPRISE_MIN)
    tour.verifier_fin()
    partie.sauver()

    def manquants():
        return [m for m in tour.agents if not (m.id in tour.etats and tour.etats[m.id].fini)]

    def noms(liste):
        return " ".join(m.mention for m in liste)

    async def avertir(liste):
        await partie.channel.send(f"⏰ **Plus qu'1 minute** sur la grille de {espion.display_name} : {noms(liste)}\n"
                                  f"Passé ce délai : **−{JEU_MALUS_RETARD} pts** de malus.")

    async def penaliser(liste):
        neufs = [m for m in liste if m.id not in tour.retards]
        for m in neufs:
            tour.retards.add(m.id)
            partie.totaux[m.id] = partie.totaux.get(m.id, 0) - JEU_MALUS_RETARD
        partie.sauver()
        if neufs:
            await partie.channel.send(f"⏰ **Temps écoulé !** Malus de **−{JEU_MALUS_RETARD} pts** pour {noms(neufs)}.\n"
                                      f"On ne passe pas à la suite : la partie vous attend, finissez votre grille (`/arreter_jeu` pour un orga si quelqu'un a disparu).")

    async def relancer(liste):
        await partie.channel.send(f"⌛ On attend toujours {noms(liste)} pour la grille de {espion.display_name}.")

    try:
        await jeu_attendre_strict(tour.evt, tour.fin, CODENAMES_UNITE, manquants, avertir, penaliser, relancer)
    finally:
        tour.clos = True
    try:
        await msg.edit(view=None)
    except discord.HTTPException:
        pass

    resultats = {}
    for uid, e in tour.etats.items():
        o, b, n = e.compte("O"), e.compte("B"), e.compte("N")
        resultats[uid] = (codenames_score_agent_revele(e.revele, partie.blanc_continue), o, b, n)
        partie.totaux[uid] += resultats[uid][0]
    score_espion = codenames_score_espion([(s, b, n) for (s, o, b, n) in resultats.values()])
    partie.totaux[espion.id] += score_espion
    partie.tour = None
    partie.rang = rang                                  # prochaine grille à jouer (rang = numéro de celle-ci, 1..n)
    partie.sauver()
    await partie.channel.send(embed=codenames_resultat_embed(tour, resultats, score_espion, rang, total))


async def codenames_derouler(partie, reprise=False):
    """Déroule (ou reprend) toute la partie, de la phase des indices au classement final."""
    channel = partie.channel
    joueurs = partie.joueurs
    pings = " ".join(m.mention for m in joueurs)

    if partie.phase == "indices":
        if reprise:
            partie.fin_indice = max(partie.fin_indice, time.time() + CODENAMES_REPRISE_MIN)
            partie.sauver()
        partie.ouvert = True
        if len(partie.indices) >= len(joueurs):
            partie.tous.set()

        def manquants():
            return [m for m in joueurs if m.id not in partie.indices]

        def noms(liste):
            return " ".join(m.mention for m in liste)

        async def avertir(liste):
            await channel.send(f"⏰ **Plus qu'1 minute** pour envoyer ton indice : {noms(liste)}\n"
                               f"Passé ce délai : **−{JEU_MALUS_RETARD} pts** de malus.")

        async def penaliser(liste):
            neufs = [m for m in liste if m.id not in partie.retards_indice]
            for m in neufs:
                partie.retards_indice.add(m.id)
                partie.totaux[m.id] = partie.totaux.get(m.id, 0) - JEU_MALUS_RETARD
            partie.sauver()
            if neufs:
                await channel.send(f"⏰ **Temps écoulé !** Malus de **−{JEU_MALUS_RETARD} pts** pour {noms(neufs)} qui n'ont pas envoyé leur indice.\n"
                                   f"On ne passe pas à la suite : la partie attend tous les indices (`/arreter_jeu` pour un orga si quelqu'un a disparu).")

        async def relancer(liste):
            await channel.send(f"⌛ On attend toujours l'indice de {noms(liste)}.")

        await jeu_attendre_strict(partie.tous, partie.fin_indice, CODENAMES_UNITE, manquants, avertir, penaliser, relancer)
        partie.ouvert = False
        try:
            if partie.panel is not None:
                await partie.panel.edit(content=partie.texte_panel(), view=None)
        except discord.HTTPException:
            pass

        espions = [m for m in joueurs if m.id in partie.indices]
        partie.espions = [m.id for m in espions]
        partie.phase, partie.rang = "jeu", 0
        partie.sauver()
        await channel.send(f"🎬 **C'est parti, on commence à jouer !** {len(espions)} grille(s) à jouer.\n{pings}")

    # --- phase 2 : les grilles une par une ---
    par_id = {m.id: m for m in joueurs}
    total = len(partie.espions)
    premiere = True
    while partie.rang < total:
        if not (reprise and premiere and partie.tour_sauve):
            await asyncio.sleep(3)
        premiere = False
        await codenames_jouer_grille(partie, par_id[partie.espions[partie.rang]], partie.rang + 1, total)

    # --- classement final ---
    medailles = ["🥇", "🥈", "🥉"]
    classement = sorted(partie.totaux.items(), key=lambda x: x[1], reverse=True)
    lignes = [f"{medailles[i] if i < 3 else '▫️'} {par_id[uid].mention} — **{pts}** pt(s)" for i, (uid, pts) in enumerate(classement)]
    await channel.send(embed=discord.Embed(
        title="🏆 Classement final — Codenames foot",
        description="Total = score d'espion + scores d'agent sur les grilles des autres.\n\n" + "\n".join(lignes),
        color=discord.Color.gold()))
    codenames_oublier(channel.id)


async def codenames_executer(partie, reprise=False):
    channel = partie.channel
    CODENAMES_PARTIES[channel.id] = partie
    try:
        await codenames_derouler(partie, reprise)
    finally:
        # (la sauvegarde n'est PAS effacée ici : un redémarrage du bot interrompt la tâche et la partie doit pouvoir reprendre)
        partie.ouvert = False
        if CODENAMES_PARTIES.get(channel.id) is partie:
            CODENAMES_PARTIES.pop(channel.id, None)
        parties_en_cours.discard(channel.id)
        parties_taches.pop(channel.id, None)


_codenames_reprise_faite = False


async def codenames_reprendre(bot_instance):
    """Au démarrage du bot : relance les parties de Codenames qui étaient en cours."""
    global _codenames_reprise_faite
    if _codenames_reprise_faite:
        return
    _codenames_reprise_faite = True
    for cid, d in list(codenames_charger_tout().items()):
        try:
            channel = bot_instance.get_channel(int(cid)) or await bot_instance.fetch_channel(int(cid))
            joueurs = []
            for uid in d["joueurs"]:
                m = channel.guild.get_member(uid)
                if m is None:
                    try:
                        m = await channel.guild.fetch_member(uid)
                    except Exception:
                        m = None
                if m is not None:
                    joueurs.append(m)
            if len(joueurs) < 3 or len(joueurs) != len(d["joueurs"]):
                raise RuntimeError("joueurs introuvables")
            partie = CodenamesPartie.depuis_dict(channel, joueurs, d)
            if d.get("panel_id"):
                try:
                    partie.panel = await channel.fetch_message(d["panel_id"])
                except Exception:
                    partie.panel = None
        except Exception as e:
            print(f"⚠️ Partie de Codenames non reprise (salon {cid}) : {e}")
            codenames_oublier(int(cid))
            continue
        if channel.id in parties_en_cours:
            continue
        parties_en_cours.add(channel.id)
        try:
            await channel.send("♻️ **Le bot a redémarré : la partie reprend là où elle en était.**\n" + " ".join(m.mention for m in joueurs))
        except discord.HTTPException:
            pass
        tache = asyncio.create_task(codenames_executer(partie, reprise=True))
        parties_taches[channel.id] = (tache, d["lanceur"])
        print(f"♻️ Codenames repris dans le salon {cid}")


@bot.tree.command(name="codenames", description="Codenames foot (organisateurs uniquement)")
@app_commands.default_permissions(manage_messages=True)
@app_commands.guild_only()
@app_commands.describe(
    role="(Optionnel) un rôle dont tu pourras ajouter tous les membres d'un clic",
    temps_indice="Minutes laissées à chaque espion pour envoyer son indice (défaut : 5)",
    temps_grille="Minutes laissées aux agents pour jouer chaque grille (défaut : 2)",
    blanc_continue="Option : un ⬜ ne finit pas le tour, mais les 🟥 suivants ne valent que 50 pts"
)
async def slash_codenames(
    interaction: discord.Interaction,
    role: discord.Role = None,
    temps_indice: app_commands.Range[int, 1, 30] = 5,
    temps_grille: app_commands.Range[int, 1, 15] = 2,
    blanc_continue: bool = False
):
    # Commande réservée aux orgas : aux autres on ne dévoile rien.
    if not is_staff(interaction.user):
        await interaction.response.send_message("⛔ Tu n'as pas la permission d'utiliser cette commande.", ephemeral=True)
        return

    guild = interaction.guild
    role_membres = [m for m in (role.members if role else []) if not m.bot]      # raccourci seulement si le lanceur donne un rôle
    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    partie = None
    try:
        # le lanceur dit explicitement qui joue (la liste démarre vide)
        joueurs = await jeu_choisir_joueurs(interaction, "🕵️ **Codenames foot**", [], role_membres, 3)
        if joueurs is None:
            return
        random.shuffle(joueurs)
        grilles = codenames_tirer_grilles(len(joueurs))
        partie = CodenamesPartie(channel, joueurs, grilles, temps_indice, temps_grille, interaction.user.id, blanc_continue)
        partie.fin_indice = time.time() + temps_indice * CODENAMES_UNITE
        CODENAMES_PARTIES[channel.id] = partie

        ordre = "\n".join(f"{i}. {m.display_name}" for i, m in enumerate(joueurs, 1))
        partie.panel = await channel.send(
            f"⚽🕵️ **CODENAMES FOOT — chacun pour soi**\n"
            f"{' '.join(m.mention for m in joueurs)}\n\n"
            "Chaque joueur a **sa propre grille** de 16 mots de foot : **8 🟥** à faire deviner, **5 ⬜** blancs, **3 ⬛** noirs.\n"
            "1️⃣ Clique sur **Ma grille** pour la voir (toi seul), puis sur **Envoyer mon indice** : "
            "**un seul mot + un nombre** (comme au Codenames : pas un mot de la grille ni une partie d'un mot de la grille). "
            "L'indice est **définitif**.\n"
            "2️⃣ Quand tout le monde a envoyé le sien, les grilles sont jouées **une par une**, dans cet ordre :\n"
            f"{ordre}\n"
            "3️⃣ Sur la grille des autres, tu joues **seul et en privé** : un mot cliqué est révélé tout de suite, rien qu'à toi. "
            "N'importe quel mot 🟥 compte. Ton tour s'arrête quand tu as trouvé le **nombre** de 🟥 de l'indice, "
            + ("au **1er ⬛** ou au **2e ⬜ d'affilée**, et tu ne peux **pas t'arrêter tout seul**. Un **⬜ seul ne met pas fin au tour**, mais les 🟥 trouvés **après** un ⬜ ne valent que **50 pts** au lieu de 100.\n"
               if blanc_continue else "au **2e ⬜** (le 1er est une seconde chance) ou au **1er ⬛**.\n")
            + f"⏳ **{temps_indice} min** pour envoyer ton indice · **{temps_grille} min** par grille pour les agents.\n"
            + f"⏰ Passé le temps, la partie **n'avance jamais sans toi** : chaque retardataire prend **−{JEU_MALUS_RETARD} pts** de malus (prévenu 1 min avant) et on l'attend.\n\n"
            + partie.texte_panel(),
            view=CodenamesPanel())
        partie.panel_id = partie.panel.id
        partie.sauver()
        await codenames_derouler(partie)
    finally:
        # (la sauvegarde n'est PAS effacée ici : si le bot redémarre, la partie reprend)
        if partie is not None:
            partie.ouvert = False
        if partie is not None and CODENAMES_PARTIES.get(channel.id) is partie:
            CODENAMES_PARTIES.pop(channel.id, None)
        parties_en_cours.discard(channel.id)
        parties_taches.pop(channel.id, None)


@bot.tree.command(name="arreter_jeu", description="🛑 Arrête la partie en cours dans ce salon (lanceur ou orga)")
async def slash_arreter_jeu(interaction: discord.Interaction):
    channel = interaction.channel
    if channel.id not in parties_en_cours and channel.id not in SQT_PARTIES and channel.id not in CODENAMES_PARTIES and channel.id not in T10_PARTIES:
        # rien en mémoire : une partie « fantôme » (bot redémarré, sauvegarde restée sur le disque) est nettoyée par un orga
        restes = str(channel.id) in codenames_charger_tout() or str(channel.id) in sqt_sauvegardes() or str(channel.id) in top10_sauvegardes()
        if restes and is_staff(interaction.user):
            codenames_oublier(channel.id)
            sqt_oublier(channel.id)
            top10_oublier(channel.id)
            await interaction.response.send_message("🧹 Il n'y avait plus de partie active ici (le bot a redémarré) : j'ai nettoyé ce qui restait.")
        else:
            await interaction.response.send_message("ℹ️ Aucune partie en cours dans ce salon (si les boutons d'un ancien message ne répondent plus, "
                                                    "c'est que le bot a redémarré : relance une partie).", ephemeral=True)
        return
    tache, lanceur = parties_taches.get(channel.id, (None, None))
    if interaction.user.id != lanceur and not is_staff(interaction.user):
        await interaction.response.send_message("⛔ Seul celui qui a lancé la partie (ou un orga) peut l'arrêter.", ephemeral=True)
        return
    sqt = SQT_PARTIES.get(channel.id)
    if sqt is not None:                                 # Squaretwist : on retire les boutons et on efface la sauvegarde
        for msg in (sqt.msg_indices, sqt.msg_plateau):
            try:
                if msg is not None:
                    await msg.edit(view=None)
            except discord.HTTPException:
                pass
        sqt_oublier(channel.id)
    top10 = T10_PARTIES.pop(channel.id, None)
    if top10 is not None:                               # Top 10 : on retire les boutons restants
        await top10_retirer_vue(top10.panel)
    top10_oublier(channel.id)
    codenames_oublier(channel.id)                       # partie arrêtée volontairement : elle ne doit pas reprendre au prochain démarrage
    partie = CODENAMES_PARTIES.pop(channel.id, None)
    if partie is not None:
        partie.ouvert = False
        if partie.tour is not None:
            partie.tour.clos = True
    if tache is not None and not tache.done():
        tache.cancel()
    parties_en_cours.discard(channel.id)
    parties_taches.pop(channel.id, None)
    await interaction.response.send_message("🛑 La partie a été arrêtée.")


# ==========================================================
# 🔲 SQUARETWIST — jeu coopératif (n'importe qui peut le lancer)
# ==========================================================
SQT_LARGEUR = 23                     # largeur d'une carte à l'affichage (mots de 9 lettres maximum)
SQT_FICHIER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "squaretwist_parties.json")
SQT_PARTIES = {}                     # salon -> partie en cours
SQT_CELLULES = ["haut-gauche", "haut-droite", "bas-gauche", "bas-droite", "côté 1", "côté 2"]
# Les 4 faces extérieures du carré, dans le sens horaire : (cellule A, côté A, cellule B, côté B, nom).
# Côtés d'une carte : 0=Nord 1=Est 2=Sud 3=Ouest. Chaque indice relie les DEUX mots qui sont sur la même face du carré.
SQT_PAIRES = [(0, 0, 1, 0, "haut"), (1, 1, 3, 1, "droite"), (2, 2, 3, 2, "bas"), (0, 3, 2, 3, "gauche")]
SQT_MARQUES = ["⬆️", "➡️", "⬇️", "⬅️"]
SQT_ETIQUETTES = "ABCDE"

try:                                                  # rendu en image si Pillow est installé (requirements.txt), sinon rendu texte
    from PIL import Image, ImageDraw, ImageFont
    SQT_PIL = True
except Exception as _e_pil:
    SQT_PIL = False
    print(f"❌ Pillow est introuvable ou inutilisable ({_e_pil!r}) : ajoute « Pillow » dans requirements.txt (Squaretwist utilise le rendu texte en attendant).")

SQT_EXTRA = """
Chaussure, Gazon, Sueur, Victoire, Larmes, Fête, Klaxon, Drapeau, Foule, Rêve, Espoir, Pression, Bagarre, Boue, Neige, Pluie,
Soleil, Café, Pizza, Frites, Bière, Merguez, Radio, Télé, Écran, Casque, Micro, Pari, Stress, Joie, Colère, Héros, Champion,
Roi, Prince, Lion, Aigle, Coq, Diable, Ange, Fusée, Éclair, Tempête, Feu, Glace, Muraille, Mur, Pont, Tour, Clocher, Cathédrale,
Montagne, Désert, Océan, Port, Bateau, Train, Avion, Bus, Valise, Passeport, Argent, Or, Argent, Bronze, Médaille, Trophée,
Couronne, Épée, Bouclier, Armure, Chevalier, Pirate, Sorcier, Magie, Secret, Mystère, Piège, Tricherie, Honneur, Respect
"""


def _sqt_base():
    base, vus = [], set()
    for brut in (CODENAMES_TXT + "," + SQT_EXTRA).replace("\n", " ").split(","):
        mot = " ".join(brut.split())
        cle = normaliser(mot)
        if mot and " " not in mot and "-" not in mot and "'" not in mot and len(mot) <= 9 and cle not in vus:
            vus.add(cle)
            base.append(mot)
    return base


SQT_BASE = _sqt_base()


# ---------- logique pure ----------
def sqt_mot(cartes, entree, cote):
    """Mot visible sur le côté `cote` (0=N 1=E 2=S 3=O) d'une carte posée avec une rotation (quarts de tour horaires)."""
    carte, rot = entree
    return cartes[carte][(cote - rot) % 4]


def sqt_roles(p) -> dict:
    """Rôles du carré en cours : rotations / positions / validation. Ils tournent d'un carré à l'autre.
    Avec 3 joueurs un solveur cumule 2 rôles, avec 2 joueurs le seul solveur cumule les 3. L'hôte peut prendre la main."""
    auteur = p.joueurs[p.k]
    if p.main_hote and p.hote_id != auteur.id:
        return {"rot": p.hote_id, "pos": p.hote_id, "val": p.hote_id}
    solveurs = [m for m in p.joueurs if m.id != auteur.id]
    n = len(solveurs)
    return {"rot": solveurs[p.k % n].id, "pos": solveurs[(p.k + 1) % n].id, "val": solveurs[(p.k + 2) % n].id}


def sqt_pivoter(slots, sens):
    """Pivote le carré entier d'un quart de tour (sens=+1 horaire, -1 anti-horaire) : les 4 cartes changent de place ET tournent."""
    cw = {0: 1, 1: 3, 3: 2, 2: 0}
    mv = cw if sens > 0 else {v: k for k, v in cw.items()}
    nouv = list(slots)
    for c in range(4):
        e = slots[c]
        nouv[mv[c]] = None if e is None else [e[0], (e[1] + sens) % 4]
    return nouv


def sqt_verts(sol, slots) -> list:
    """Pour chacune des 4 cellules : True (vert) si c'est la bonne carte avec la bonne rotation."""
    return [bool(slots[c] is not None and slots[c][0] == sol[c][0] and slots[c][1] % 4 == sol[c][1]) for c in range(4)]


def sqt_melanger(sol):
    """Position de départ des solveurs : 5 cartes mélangées (4 dans le carré, 1 sur le côté, 1 emplacement vide), rotations au hasard."""
    while True:
        ordre = list(range(5))
        random.shuffle(ordre)
        slots = [[ordre[i], random.randint(0, 3)] for i in range(5)] + [None]
        if not all(sqt_verts(sol, slots)):
            return slots


def sqt_generer(joueurs):
    """Pour chaque joueur : 5 cartes de 4 mots (20 mots, jamais répétés dans la partie), le carré de l'auteur et les étiquettes."""
    mots = random.sample(SQT_BASE, 20 * len(joueurs))
    donnees = {}
    for i, m in enumerate(joueurs):
        cartes = [mots[i * 20 + c * 4: i * 20 + c * 4 + 4] for c in range(5)]
        sol = [[c, random.randint(0, 3)] for c in range(4)]          # case c du carré = carte c, avec une rotation
        lettres = list(SQT_ETIQUETTES)
        random.shuffle(lettres)
        donnees[m.id] = {"cartes": cartes, "sol": sol, "labels": lettres}
    return donnees


def sqt_indice_erreur(indice, cartes):
    """Même règle que Codenames : un seul mot, ni un mot des cartes, ni une partie d'un mot des cartes."""
    tous = [mot for carte in cartes for mot in carte]
    return codenames_indice_erreur(indice, tous)


# ---------- affichage ----------
def sqt_carte_lignes(cartes, entree, lettre, jeton=None):
    """3 lignes de SQT_LARGEUR caractères pour une carte (rendu texte de secours)."""
    L = SQT_LARGEUR
    if entree is None:
        return [" " * L, "(vide)".center(L), " " * L]
    n, e, s, o = (sqt_mot(cartes, entree, k) for k in range(4))
    jeton = jeton or f"[{lettre}]"
    return [n.center(L), f"{o:>9} {jeton} {e:<9}", s.center(L)]


def sqt_bloc_carre(cartes, labels, entrees, jetons=None, indices=None):
    """Rendu texte de secours : le carré 2×2 avec les 4 indices autour (haut, bas, gauche, droite)."""
    L = SQT_LARGEUR
    larg = 2 * L + 5
    cell = []
    for c in range(4):
        e = entrees[c]
        lettre = labels[e[0]] if e is not None else " "
        cell.append(sqt_carte_lignes(cartes, e, lettre, (jetons or {}).get(c)))
    ind = [(indices[k] if indices and indices[k] else "…").upper() for k in range(4)]
    lignes = [f"⬆ {ind[0]} ⬆".center(larg)]
    for rang, (a, b) in enumerate(((0, 1), (2, 3))):
        lignes += [cell[a][i] + "     " + cell[b][i] for i in range(3)]
        if rang == 0:
            g, d = f"⬅ {ind[3]}"[:24], f"{ind[1]} ➡"[:24]
            lignes.append(g + " " * max(1, larg - len(g) - len(d)) + d)
    lignes.append(f"⬇ {ind[2]} ⬇".center(larg))
    return "\n".join(l.rstrip() for l in lignes)


def sqt_bloc_cote(cartes, labels, entrees):
    a = sqt_carte_lignes(cartes, entrees[0], labels[entrees[0][0]] if entrees[0] else " ")
    b = sqt_carte_lignes(cartes, entrees[1], labels[entrees[1][0]] if entrees[1] else " ")
    return "\n".join((a[i] + "     " + b[i]).rstrip() for i in range(3))


def sqt_mots_jonction(cartes, entrees, k):
    """Les deux mots qui sont sur la face k du carré (haut / droite / bas / gauche) : l'indice k doit les relier."""
    ca, sa, cb, sb, _ = SQT_PAIRES[k]
    return sqt_mot(cartes, entrees[ca], sa), sqt_mot(cartes, entrees[cb], sb)


# ---------- rendu en image (Pillow) ----------
SQT_COULEUR_FOND = (30, 31, 34)
SQT_COULEUR_CARTE = (49, 51, 56)
SQT_COULEURS_FACES = [(255, 159, 67), (87, 214, 125), (88, 166, 255), (255, 121, 198)]      # haut, droite, bas, gauche
SQT_COULEURS_LETTRES = {"A": (237, 66, 69), "B": (88, 101, 242), "C": (59, 165, 93), "D": (250, 166, 26), "E": (155, 89, 182)}
SQT_POLICES = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
               "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
               "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf"]
_sqt_polices = {}


def sqt_police(taille):
    taille = max(8, int(taille))
    if taille not in _sqt_polices:
        police = None
        for chemin in SQT_POLICES:
            try:
                police = ImageFont.truetype(chemin, taille)
                break
            except OSError:
                continue
        if police is None:
            try:
                police = ImageFont.load_default(size=taille)
            except TypeError:
                police = ImageFont.load_default()
        _sqt_polices[taille] = police
    return _sqt_polices[taille]


def sqt_texte_ajuste(d, xy, texte, taille, largeur_max, couleur, ancre="mm"):
    """Écrit un texte en réduisant la police jusqu'à ce qu'il tienne dans `largeur_max`."""
    while taille > 9 and d.textlength(texte, font=sqt_police(taille)) > largeur_max:
        taille -= 1
    d.text(xy, texte, font=sqt_police(taille), fill=couleur, anchor=ancre)


def sqt_dessiner_carte(d, x, y, t, cartes, entree, lettre, faces=None, bordure=None, marque=None, selection=False):
    """Une carte : fond arrondi, 4 mots (un par côté), pastille de lettre au centre.
    faces : {côté_de_la_carte: couleur} pour les mots situés sur une face extérieure du carré."""
    fond = SQT_COULEUR_CARTE
    if entree is None:
        # emplacement vide : contour pointillé
        d.rounded_rectangle([x, y, x + t, y + t], radius=int(t * 0.08), fill=(38, 39, 43))
        pas = max(8, t // 14)
        for i in range(0, t, pas * 2):
            for (a, b, c, e) in ((x + i, y, x + min(i + pas, t), y), (x + i, y + t, x + min(i + pas, t), y + t),
                                 (x, y + i, x, y + min(i + pas, t)), (x + t, y + i, x + t, y + min(i + pas, t))):
                d.line([a, b, c, e], fill=(110, 114, 122), width=3)
        d.text((x + t / 2, y + t / 2), "vide", font=sqt_police(t * 0.09), fill=(110, 114, 122), anchor="mm")
        if selection:
            d.rounded_rectangle([x - 4, y - 4, x + t + 4, y + t + 4], radius=int(t * 0.1), outline=(255, 221, 0), width=6)
        return
    couleur = bordure or SQT_COULEURS_LETTRES[lettre]
    d.rounded_rectangle([x, y, x + t, y + t], radius=int(t * 0.08), fill=fond, outline=couleur, width=max(3, t // 70))
    mots = [sqt_mot(cartes, entree, k) for k in range(4)]
    marge = t * 0.05
    taille = t * 0.075
    for k, mot in enumerate(mots):
        col = (faces or {}).get(k, (190, 194, 201))
        gras = taille * (1.15 if k in (faces or {}) else 1.0)
        if k == 0:
            sqt_texte_ajuste(d, (x + t / 2, y + t * 0.12), mot, gras, t * 0.62, col)
        elif k == 2:
            sqt_texte_ajuste(d, (x + t / 2, y + t - t * 0.12), mot, gras, t * 0.62, col)
        elif k == 3:
            sqt_texte_ajuste(d, (x + marge * 1.4, y + t / 2), mot, gras, t * 0.30, col, "lm")
        else:
            sqt_texte_ajuste(d, (x + t - marge * 1.4, y + t / 2), mot, gras, t * 0.30, col, "rm")
    # pastille de lettre au centre
    r = t * 0.085
    d.ellipse([x + t / 2 - r, y + t / 2 - r, x + t / 2 + r, y + t / 2 + r], fill=SQT_COULEURS_LETTRES[lettre])
    d.text((x + t / 2, y + t / 2), lettre, font=sqt_police(r * 1.2), fill=(255, 255, 255), anchor="mm")
    if marque is not None:                                      # débrief : ✓ vert / ✗ orange dessinés à la main (pas de glyphe)
        cx, cy, q = x + t - t * 0.09, y + t * 0.09, t * 0.06
        d.ellipse([cx - q * 1.6, cy - q * 1.6, cx + q * 1.6, cy + q * 1.6], fill=(59, 165, 93) if marque else (240, 136, 62))
        if marque:
            d.line([cx - q, cy, cx - q * 0.25, cy + q * 0.8, cx + q, cy - q * 0.8], fill=(255, 255, 255), width=max(3, int(t * 0.014)))
        else:
            d.line([cx - q * 0.8, cy - q * 0.8, cx + q * 0.8, cy + q * 0.8], fill=(255, 255, 255), width=max(3, int(t * 0.014)))
            d.line([cx - q * 0.8, cy + q * 0.8, cx + q * 0.8, cy - q * 0.8], fill=(255, 255, 255), width=max(3, int(t * 0.014)))
    if selection:
        d.rounded_rectangle([x - 4, y - 4, x + t + 4, y + t + 4], radius=int(t * 0.1), outline=(255, 221, 0), width=6)


def sqt_png(cartes, labels, entrees, indices=None, marques=None, selection=None, hors_carre=True):
    """Image du plateau : le carré 2×2 au centre, les 4 indices sur les 4 faces extérieures (haut, droite, bas, gauche),
    et les cartes hors du carré en dessous. Renvoie des octets PNG."""
    CW, G, MX, MY = 340, 16, 215, 100
    W = 2 * MX + 2 * CW + G
    H_carre = 2 * MY + 2 * CW + G
    SW = int(CW * 0.6)
    H = H_carre + (SW + 90 if hors_carre else 10)
    img = Image.new("RGB", (W, H), SQT_COULEUR_FOND)
    d = ImageDraw.Draw(img)
    pos = {0: (MX, MY), 1: (MX + CW + G, MY), 2: (MX, MY + CW + G), 3: (MX + CW + G, MY + CW + G)}
    # mots situés sur une face extérieure : colorés selon la face
    expose = {c: {} for c in range(4)}
    for k, (ca, sa, cb, sb, _) in enumerate(SQT_PAIRES):
        expose[ca][sa] = SQT_COULEURS_FACES[k]
        expose[cb][sb] = SQT_COULEURS_FACES[k]
    for c in range(4):
        e = entrees[c]
        lettre = labels[e[0]] if e is not None else "A"
        sqt_dessiner_carte(d, pos[c][0], pos[c][1], CW, cartes, e, lettre, faces=expose[c],
                           marque=(marques[c] if marques and e is not None else None),
                           bordure=((59, 165, 93) if marques and marques[c] else (240, 136, 62)) if marques and e is not None else None,
                           selection=(selection == c))
    # les 4 indices, sur les 4 faces
    cx_haut = MX + CW + G / 2
    cy_gauche = MY + CW + G / 2
    for k, (ca, sa, cb, sb, nom) in enumerate(SQT_PAIRES):
        couleur = SQT_COULEURS_FACES[k]
        texte = (indices[k] if indices and indices[k] else "…").upper()
        if k == 0:
            cx, cy, largeur = cx_haut, MY / 2 - 6, 2 * CW - 40
            d.line([MX + CW / 2, MY - 14, MX + CW + G + CW / 2, MY - 14], fill=couleur, width=4)
            d.line([MX + CW / 2, MY - 14, MX + CW / 2, MY - 4], fill=couleur, width=4)
            d.line([MX + CW + G + CW / 2, MY - 14, MX + CW + G + CW / 2, MY - 4], fill=couleur, width=4)
        elif k == 2:
            cx, cy, largeur = cx_haut, MY + 2 * CW + G + MY / 2 + 6, 2 * CW - 40
            yb = MY + 2 * CW + G + 14
            d.line([MX + CW / 2, yb, MX + CW + G + CW / 2, yb], fill=couleur, width=4)
            d.line([MX + CW / 2, yb, MX + CW / 2, yb - 10], fill=couleur, width=4)
            d.line([MX + CW + G + CW / 2, yb, MX + CW + G + CW / 2, yb - 10], fill=couleur, width=4)
        elif k == 3:
            cx, cy, largeur = MX / 2 - 6, cy_gauche, MX - 36
            d.line([MX - 14, MY + CW / 2, MX - 14, MY + CW + G + CW / 2], fill=couleur, width=4)
            d.line([MX - 14, MY + CW / 2, MX - 4, MY + CW / 2], fill=couleur, width=4)
            d.line([MX - 14, MY + CW + G + CW / 2, MX - 4, MY + CW + G + CW / 2], fill=couleur, width=4)
        else:
            cx, cy, largeur = MX + 2 * CW + G + MX / 2 + 6, cy_gauche, MX - 36
            xr = MX + 2 * CW + G + 14
            d.line([xr, MY + CW / 2, xr, MY + CW + G + CW / 2], fill=couleur, width=4)
            d.line([xr, MY + CW / 2, xr - 10, MY + CW / 2], fill=couleur, width=4)
            d.line([xr, MY + CW + G + CW / 2, xr - 10, MY + CW + G + CW / 2], fill=couleur, width=4)
        taille = 30
        while taille > 10 and d.textlength(texte, font=sqt_police(taille)) > largeur - 24:
            taille -= 1
        w = min(largeur, d.textlength(texte, font=sqt_police(taille)) + 36)
        d.rounded_rectangle([cx - w / 2, cy - 26, cx + w / 2, cy + 26], radius=16, fill=couleur)
        d.text((cx, cy), texte, font=sqt_police(taille), fill=(30, 31, 34), anchor="mm")
    if hors_carre:
        d.text((W / 2, H_carre + 6), "HORS DU CARRÉ", font=sqt_police(22), fill=(130, 135, 143), anchor="mt")
        for i, e in enumerate(entrees[4:6]):
            x = int(W / 2 - SW - 12) if i == 0 else int(W / 2 + 12)
            lettre = labels[e[0]] if e is not None else "A"
            sqt_dessiner_carte(d, x, H_carre + 46, SW, cartes, e, lettre, selection=(selection == 4 + i))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=False)
    return buf.getvalue()


async def sqt_fichier(nom, cartes, labels, entrees, **kw):
    """discord.File de l'image du plateau, calculée hors de la boucle d'événements."""
    octets = await asyncio.to_thread(sqt_png, cartes, labels, entrees, **kw)
    return discord.File(io.BytesIO(octets), filename=nom)


class SqtPartie:
    """État d'une partie de Squaretwist. Recopié dans un fichier à chaque changement (survit à un redémarrage)."""
    def __init__(self, channel, joueurs, hote_id, donnees):
        self.channel = channel
        self.joueurs = joueurs
        self.hote_id = hote_id
        self.donnees = donnees                                   # uid -> {cartes, sol, labels}
        self.indices = {m.id: ["", "", "", ""] for m in joueurs}
        self.valide = {m.id: [False] * 4 for m in joueurs}
        self.phase = "indices"                                   # indices -> resolution -> debrief -> (suivant) -> fin
        self.k = 0                                               # carré en cours (index du joueur auteur)
        self.slots = [None] * 6
        self.sel = None                                          # emplacement sélectionné par le maître des positions
        self.main_hote = False
        self.verts = None
        self.scores = []
        self.msg_indices = None
        self.msg_plateau = None
        self.indices_id = None
        self.plateau_id = None

    # --- sérialisation ---
    def vers_dict(self):
        return {
            "channel": self.channel.id, "hote": self.hote_id, "joueurs": [m.id for m in self.joueurs],
            "donnees": {str(u): d for u, d in self.donnees.items()},
            "indices": {str(u): v for u, v in self.indices.items()}, "valide": {str(u): v for u, v in self.valide.items()},
            "phase": self.phase, "k": self.k, "slots": self.slots, "sel": self.sel, "main_hote": self.main_hote,
            "verts": self.verts, "scores": self.scores, "indices_id": self.indices_id, "plateau_id": self.plateau_id,
        }

    def sauver(self):
        try:
            try:
                with open(SQT_FICHIER, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except (FileNotFoundError, json.JSONDecodeError):
                data = {}
            data[str(self.channel.id)] = self.vers_dict()
            tmp = SQT_FICHIER + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, SQT_FICHIER)
        except OSError as e:
            print(f"⚠️ Impossible de sauvegarder la partie de Squaretwist : {e}")

    @classmethod
    def depuis_dict(cls, channel, joueurs, d):
        p = cls(channel, joueurs, d["hote"], {int(u): v for u, v in d["donnees"].items()})
        p.indices = {int(u): v for u, v in d["indices"].items()}
        p.valide = {int(u): v for u, v in d["valide"].items()}
        p.phase, p.k, p.slots, p.sel, p.main_hote = d["phase"], d["k"], d["slots"], d["sel"], d["main_hote"]
        p.verts, p.scores = d["verts"], d["scores"]
        p.indices_id, p.plateau_id = d.get("indices_id"), d.get("plateau_id")
        return p

    # --- accès pratiques ---
    @property
    def auteur(self):
        return self.joueurs[self.k]

    def cartes(self, uid=None):
        return self.donnees[uid if uid is not None else self.auteur.id]["cartes"]

    def labels(self, uid=None):
        return self.donnees[uid if uid is not None else self.auteur.id]["labels"]

    def sol(self, uid=None):
        return self.donnees[uid if uid is not None else self.auteur.id]["sol"]

    def entrees_auteur(self, uid):
        """Le carré tel que l'auteur l'a construit (4 cartes) + la carte en trop et un emplacement vide."""
        return [tuple(e) for e in self.sol(uid)] + [(4, 0), None]

    def total(self):
        return sum(self.scores)

    # --- textes ---
    def texte_indices(self) -> str:
        lignes = []
        for m in self.joueurs:
            n = sum(1 for v in self.valide[m.id] if v)
            lignes.append(f"{'✅' if n == 4 else '⏳'} {m.display_name} — {n}/4 indices validés")
        return "\n".join(lignes)

    def texte_roles(self) -> str:
        r = sqt_roles(self)
        return (f"🔄 Rotations : <@{r['rot']}> · 🧩 Positions : <@{r['pos']}> · ✅ Validation : <@{r['val']}>"
                + ("  — 🙋 **l'hôte a la main**" if self.main_hote else ""))

    def legende(self, avec_mots=False) -> str:
        auteur = self.auteur.id
        lignes = []
        for k, (_, _, _, _, nom) in enumerate(SQT_PAIRES):
            texte = self.indices[auteur][k].upper()
            ligne = f"{SQT_MARQUES[k]} **{nom}** : **{texte}**"
            if avec_mots:
                a, b = sqt_mots_jonction(self.cartes(), self.entrees_auteur(auteur), k)
                ligne += f"  *({a} + {b})*"
            lignes.append(ligne)
        return "\n".join(lignes)

    def entetes_plateau(self) -> str:
        sel = f"\n🎯 Emplacement sélectionné : **{SQT_CELLULES[self.sel]}**" if self.sel is not None else ""
        return (f"🔲 **SQUARETWIST** — carré **{self.k + 1}/{len(self.joueurs)}** de {self.auteur.mention} (il ne touche à rien) · "
                f"score de l'équipe : **{self.total()}**\n{self.texte_roles()}{sel}")

    def entrees_plateau(self):
        return [tuple(e) if e else None for e in self.slots]

    async def contenu_plateau(self):
        """(texte, embeds, fichiers) du message public pendant la résolution."""
        cartes, labels, entrees = self.cartes(), self.labels(), self.entrees_plateau()
        indices = self.indices[self.auteur.id]
        if SQT_PIL:
            fichier = await sqt_fichier("plateau.png", cartes, labels, entrees, indices=indices, selection=self.sel)
            embed = discord.Embed(title="Retrouvez la place et l'orientation des 4 cartes",
                                  description="Chaque indice relie les **deux mots de sa face** du carré.", color=discord.Color.blurple())
            embed.set_image(url="attachment://plateau.png")
            return f"{self.entetes_plateau()}\n{self.legende()}", [embed], [fichier]
        t = (f"{self.entetes_plateau()}\n```\n{sqt_bloc_carre(cartes, labels, entrees, indices=indices)}\n```"
             f"Hors du carré :\n```\n{sqt_bloc_cote(cartes, labels, entrees[4:6])}\n```"
             f"**Indices** (chacun relie les deux mots de sa face) :\n{self.legende()}")
        return t[:1990], [], []

    async def contenu_debrief(self):
        """(texte, embeds, fichiers) du débrief : le carré des solveurs (vert / orange) puis la solution."""
        cartes, labels, entrees = self.cartes(), self.labels(), self.entrees_plateau()
        indices = self.indices[self.auteur.id]
        sol = [tuple(e) for e in self.sol()] + [None, None]
        nb = sum(self.verts)
        entete = (f"🔲 **Carré {self.k + 1}/{len(self.joueurs)} de {self.auteur.mention} — débrief** : **{nb}/4** 🟩 · "
                  f"score de l'équipe : **{self.total()}**")
        legende = f"**Indices** :\n{self.legende(avec_mots=True)}"
        if SQT_PIL:
            f1 = await sqt_fichier("resultat.png", cartes, labels, entrees, indices=indices, marques=self.verts, hors_carre=False)
            f2 = await sqt_fichier("solution.png", cartes, labels, sol, indices=indices, hors_carre=False)
            e1 = discord.Embed(title="Votre carré — vert : bonne place et bonne rotation, orange : raté",
                               color=discord.Color.green() if nb == 4 else discord.Color.orange())
            e1.set_image(url="attachment://resultat.png")
            e2 = discord.Embed(title="La solution", color=discord.Color.blurple())
            e2.set_image(url="attachment://solution.png")
            return f"{entete}\n{legende}"[:1990], [e1, e2], [f1, f2]
        jetons = {c: (f"✓{labels[entrees[c][0]]}✓" if self.verts[c] else f"✗{labels[entrees[c][0]]}✗") for c in range(4) if entrees[c]}
        t = (f"{entete}\nVotre carré (✓ = bonne place et bonne rotation, ✗ = raté) :\n```\n"
             f"{sqt_bloc_carre(cartes, labels, entrees, jetons, indices)}\n```La solution :\n```\n"
             f"{sqt_bloc_carre(cartes, labels, sol, None, indices)}\n```{legende}")
        return t[:1990], [], []


async def sqt_repondre(interaction, rendu, vue, edition):
    """Répond (message privé) ou édite le message privé avec (texte, embeds, fichiers) + une vue."""
    content, embeds, files = rendu
    if edition:
        await interaction.response.edit_message(content=content, embeds=embeds, attachments=files, view=vue)
    else:
        await interaction.response.send_message(content=content, embeds=embeds, files=files, view=vue, ephemeral=True)


# ---------- panneau « indices » ----------
class SqtAuteurView(View):
    """Panneau privé d'un joueur : son carré, ses 4 indices (valider / dévalider chacun)."""
    def __init__(self, partie, uid):
        super().__init__(timeout=None)
        self.partie, self.uid = partie, uid
        self.construire()

    def construire(self):
        self.clear_items()
        p = self.partie
        for k in range(4):
            ok = p.valide[self.uid][k]
            b = Button(label=f"{SQT_MARQUES[k]} {'✅ validé' if ok else '⬜ à valider'}",
                       style=discord.ButtonStyle.success if ok else discord.ButtonStyle.secondary, row=0 if k < 2 else 1)
            b.callback = self.faire_bascule(k)
            self.add_item(b)
        e = Button(label="Écrire / modifier mes indices", emoji="✏️", style=discord.ButtonStyle.primary, row=2)
        e.callback = self.ecrire
        self.add_item(e)

    def texte(self, remarque="") -> str:
        p, uid = self.partie, self.uid
        d = p.donnees[uid]
        entrees = p.entrees_auteur(uid)
        lignes = []
        for k, (_, _, _, _, nom) in enumerate(SQT_PAIRES):
            a, b = sqt_mots_jonction(d["cartes"], entrees, k)
            txt = p.indices[uid][k]
            lignes.append(f"{SQT_MARQUES[k]} **{nom}** — **{a}** + **{b}** : "
                          + (f"« {txt} » {'✅' if p.valide[uid][k] else '⬜'}" if txt else "*(à écrire)*"))
        return ("🗂️ **Ton carré** (toi seul le vois) : 4 cartes au centre, un mot sur chaque côté de chaque carte, plus une 5ᵉ carte en trop.\n"
                "Sur chacune des **4 faces extérieures** du carré (haut, droite, bas, gauche) se trouvent **2 mots** : "
                "écris **un indice par face**, qui doit faire penser à ces **deux mots à la fois** (pas un mot des cartes). "
                "Puis **valide** chaque indice (tu peux le dévalider à tout moment). La manche démarre quand **tout le monde** a validé ses 4 indices.\n\n"
                + "\n".join(lignes) + (f"\n\n{remarque}" if remarque else ""))[:1990]

    async def rendu(self, remarque=""):
        """(texte, embeds, fichiers) du message privé : l'image de ton carré avec tes indices sur les 4 faces."""
        p, uid = self.partie, self.uid
        d = p.donnees[uid]
        entrees = p.entrees_auteur(uid)
        if SQT_PIL:
            fichier = await sqt_fichier("carre.png", d["cartes"], d["labels"], entrees, indices=p.indices[uid])
            embed = discord.Embed(title="Ton carré", color=discord.Color.blurple())
            embed.set_image(url="attachment://carre.png")
            return self.texte(remarque), [embed], [fichier]
        t = (f"{self.texte(remarque)}\n```\n{sqt_bloc_carre(d['cartes'], d['labels'], entrees, indices=p.indices[uid])}\n```"
             f"```\n{sqt_bloc_cote(d['cartes'], d['labels'], entrees[4:6])}\n```")
        return t[:1990], [], []

    def faire_bascule(self, k):
        async def cb(interaction: discord.Interaction):
            p = self.partie
            if p.phase != "indices":
                await interaction.response.send_message("⏰ Les indices sont déjà validés.", ephemeral=True)
                return
            if not p.indices[self.uid][k]:
                await interaction.response.send_message("✏️ Écris d'abord cet indice.", ephemeral=True)
                return
            p.valide[self.uid][k] = not p.valide[self.uid][k]
            p.sauver()
            self.construire()
            await sqt_repondre(interaction, await self.rendu(), self, True)
            await sqt_maj_indices(p)
            if all(all(v) for v in p.valide.values()):
                await sqt_lancer_carre(p)
        return cb

    async def ecrire(self, interaction: discord.Interaction):
        if self.partie.phase != "indices":
            await interaction.response.send_message("⏰ Les indices sont déjà validés.", ephemeral=True)
            return
        await interaction.response.send_modal(SqtIndicesModal(self))


class SqtIndicesModal(discord.ui.Modal):
    i0 = discord.ui.TextInput(label="Indice 1", required=False, max_length=30)
    i1 = discord.ui.TextInput(label="Indice 2", required=False, max_length=30)
    i2 = discord.ui.TextInput(label="Indice 3", required=False, max_length=30)
    i3 = discord.ui.TextInput(label="Indice 4", required=False, max_length=30)

    def __init__(self, vue):
        super().__init__(title="✏️ Tes 4 indices")
        self.vue = vue
        p, uid = vue.partie, vue.uid
        d = p.donnees[uid]
        for k in range(4):
            a, b = sqt_mots_jonction(d["cartes"], p.entrees_auteur(uid), k)
            champ = getattr(self, f"i{k}")
            champ.label = f"{SQT_MARQUES[k]} {SQT_PAIRES[k][4]} : {a} + {b}"[:45]
            champ.default = p.indices[uid][k]

    async def on_submit(self, interaction: discord.Interaction):
        vue = self.vue
        p, uid = vue.partie, vue.uid
        if p.phase != "indices":
            await interaction.response.send_message("⏰ Les indices sont déjà validés.", ephemeral=True)
            return
        erreurs = []
        for k in range(4):
            texte = str(getattr(self, f"i{k}").value or "").strip()
            if texte == p.indices[uid][k]:
                continue
            if texte:
                err = sqt_indice_erreur(texte, p.cartes(uid))
                if err:
                    erreurs.append(f"{SQT_MARQUES[k]} : {err}")
                    continue
            p.indices[uid][k] = texte
            p.valide[uid][k] = False                              # un indice modifié doit être revalidé
        p.sauver()
        vue.construire()
        await sqt_repondre(interaction, await vue.rendu("❌ " + "\n❌ ".join(erreurs) if erreurs else ""), vue, True)
        await sqt_maj_indices(p)


class SqtIndicesView(View):
    """Bouton persistant du panneau public des indices."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Mon carré & mes indices", emoji="🗂️", style=discord.ButtonStyle.primary, custom_id="sqt:carre")
    async def bouton_carre(self, interaction: discord.Interaction, button):
        p = SQT_PARTIES.get(interaction.channel.id) if interaction.channel else None
        if p is None:
            await interaction.response.send_message("ℹ️ Cette partie n'existe plus.", ephemeral=True)
            return
        if interaction.user.id not in p.donnees:
            await interaction.response.send_message("⛔ Tu ne participes pas à cette partie.", ephemeral=True)
            return
        if p.phase != "indices":
            await interaction.response.send_message("⏰ Les indices sont déjà validés : la partie est lancée.", ephemeral=True)
            return
        vue = SqtAuteurView(p, interaction.user.id)
        await sqt_repondre(interaction, await vue.rendu(), vue, False)


async def sqt_maj_indices(p):
    try:
        if p.msg_indices is not None:
            await p.msg_indices.edit(content=SQT_ANNONCE.format(pings=" ".join(m.mention for m in p.joueurs)) + "\n\n" + p.texte_indices())
    except discord.HTTPException:
        pass


# ---------- résolution ----------
def sqt_message_cmd(p, uid):
    r = sqt_roles(p)
    return [nom for nom in ("rot", "pos", "val") if r[nom] == uid]


class SqtCommandesView(View):
    """Panneau privé d'un maître (rotations / positions / validation). Les boutons ne marchent que si tu as encore le rôle."""
    def __init__(self, partie, uid):
        super().__init__(timeout=None)
        self.partie, self.uid, self.k = partie, uid, partie.k
        self.construire()

    def construire(self):
        self.clear_items()
        p = self.partie
        roles = sqt_message_cmd(p, self.uid)
        elements = []
        if "rot" in roles:
            for lettre in SQT_ETIQUETTES:
                elements.append((f"↺ {lettre}", ("rot", lettre, -1), discord.ButtonStyle.secondary))
                elements.append((f"↻ {lettre}", ("rot", lettre, 1), discord.ButtonStyle.secondary))
            elements.append(("⟲ Pivoter le carré", ("pivot", -1), discord.ButtonStyle.primary))
            elements.append(("⟳ Pivoter le carré", ("pivot", 1), discord.ButtonStyle.primary))
        if "val" in roles:
            elements.append(("✅ Valider le carré", ("valider",), discord.ButtonStyle.success))
        for i, (label, action, style) in enumerate(elements):
            b = Button(label=label, style=style, row=i // 5)
            b.callback = self.faire_action(action)
            self.add_item(b)
        if "pos" in roles:
            base = (len(elements) + 4) // 5
            labels = p.labels()
            for i in range(6):
                e = p.slots[i]
                contenu = labels[e[0]] if e else "vide"
                b = Button(label=f"{SQT_CELLULES[i]} : {contenu}",
                           style=discord.ButtonStyle.primary if p.sel == i else discord.ButtonStyle.secondary,
                           row=base + i // 3)
                b.callback = self.faire_action(("slot", i))
                self.add_item(b)

    def texte(self) -> str:
        p = self.partie
        roles = sqt_message_cmd(p, self.uid)
        noms = {"rot": "🔄 rotations", "pos": "🧩 positions", "val": "✅ validation"}
        aide = []
        if "rot" in roles: aide.append("↺/↻ tournent une carte (la lettre est au centre de la carte) · ⟲/⟳ pivotent tout le carré")
        if "pos" in roles: aide.append("clique un emplacement puis un autre : les deux cartes s'échangent (ou la carte va dans l'emplacement vide)")
        if "val" in roles: aide.append("valide quand vous êtes d'accord")
        return f"🎛️ **Tes commandes** — {', '.join(noms[r] for r in roles)}\n" + "\n".join(aide)

    def faire_action(self, action):
        async def cb(interaction: discord.Interaction):
            await self.agir(interaction, action)
        return cb

    async def agir(self, interaction: discord.Interaction, action):
        p = self.partie
        if p.phase != "resolution" or p.k != self.k:
            await interaction.response.send_message("⏰ Ce carré est terminé : rouvre **Mes commandes** sur le carré en cours.", ephemeral=True)
            return
        roles = sqt_message_cmd(p, interaction.user.id)
        besoin = {"rot": "rot", "pivot": "rot", "slot": "pos", "valider": "val"}[action[0]]
        if besoin not in roles:
            await interaction.response.send_message("⛔ Tu n'as plus ce rôle sur ce carré : rouvre **Mes commandes**.", ephemeral=True)
            return
        if action[0] == "rot":
            carte = p.labels().index(action[1])
            for e in p.slots:
                if e is not None and e[0] == carte:
                    e[1] = (e[1] + action[2]) % 4
        elif action[0] == "pivot":
            p.slots = sqt_pivoter(p.slots, action[1])
        elif action[0] == "slot":
            i = action[1]
            if p.sel is None:
                if p.slots[i] is None:
                    await interaction.response.send_message("🧩 Choisis d'abord une carte à déplacer.", ephemeral=True)
                    return
                p.sel = i
            elif p.sel == i:
                p.sel = None
            else:
                p.slots[p.sel], p.slots[i] = p.slots[i], p.slots[p.sel]
                p.sel = None
        elif action[0] == "valider":
            if any(p.slots[c] is None for c in range(4)):
                await interaction.response.send_message("⛔ Le carré doit contenir 4 cartes avant d'être validé.", ephemeral=True)
                return
            await interaction.response.edit_message(content="✅ Carré validé !", view=None)
            await sqt_valider(p)
            return
        p.sauver()
        self.construire()
        await interaction.response.edit_message(content=self.texte(), view=self)
        await sqt_maj_plateau(p)


class SqtResolutionView(View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Mes commandes", emoji="🎛️", style=discord.ButtonStyle.primary, custom_id="sqt:cmd")
    async def bouton_cmd(self, interaction: discord.Interaction, button):
        p = SQT_PARTIES.get(interaction.channel.id) if interaction.channel else None
        if p is None or p.phase != "resolution":
            await interaction.response.send_message("ℹ️ Aucun carré en cours de résolution.", ephemeral=True)
            return
        if not sqt_message_cmd(p, interaction.user.id):
            await interaction.response.send_message(
                "👀 Tu n'as pas de rôle sur ce carré : tu observes (l'auteur ne touche à rien)." if interaction.user.id == p.auteur.id
                else "👀 Tu n'as pas de rôle sur ce carré (les rôles tournent d'un carré à l'autre).", ephemeral=True)
            return
        vue = SqtCommandesView(p, interaction.user.id)
        await interaction.response.send_message(vue.texte(), view=vue, ephemeral=True)

    @discord.ui.button(label="Main de l'hôte", emoji="🙋", style=discord.ButtonStyle.secondary, custom_id="sqt:main")
    async def bouton_main(self, interaction: discord.Interaction, button):
        p = SQT_PARTIES.get(interaction.channel.id) if interaction.channel else None
        if p is None or p.phase != "resolution":
            await interaction.response.send_message("ℹ️ Aucun carré en cours de résolution.", ephemeral=True)
            return
        if interaction.user.id != p.hote_id:
            await interaction.response.send_message("⛔ Seul l'hôte (celui qui a lancé la partie) peut reprendre la main.", ephemeral=True)
            return
        if p.hote_id == p.auteur.id:
            await interaction.response.send_message("⛔ Tu es l'auteur de ce carré : tu ne peux pas le résoudre.", ephemeral=True)
            return
        p.main_hote = not p.main_hote
        p.sel = None
        p.sauver()
        await interaction.response.send_message(
            "🙋 Tu as la main : tu cumules les 3 rôles (clique sur **Mes commandes**). Reclique ici pour la redonner."
            if p.main_hote else "🤝 Tu as redonné la main aux solveurs.", ephemeral=True)
        await sqt_maj_plateau(p)


class SqtDebriefView(View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Carré suivant", emoji="➡️", style=discord.ButtonStyle.success, custom_id="sqt:suiv")
    async def bouton_suivant(self, interaction: discord.Interaction, button):
        p = SQT_PARTIES.get(interaction.channel.id) if interaction.channel else None
        if p is None or p.phase != "debrief":
            await interaction.response.send_message("ℹ️ Rien à passer pour le moment.", ephemeral=True)
            return
        if interaction.user.id not in (p.auteur.id, p.hote_id):
            await interaction.response.send_message("⛔ Seuls l'auteur du carré et l'hôte peuvent passer au carré suivant.", ephemeral=True)
            return
        await interaction.response.defer()
        await sqt_suivant(p)


SQT_ANNONCE = (
    "🔲 **SQUARETWIST — jeu coopératif** (une seule équipe, un seul score)\n{pings}\n\n"
    "**But** : retrouver, grâce aux indices, la **place** et l'**orientation** des 4 cartes du carré de chaque joueur.\n"
    "1️⃣ Chacun a un carré de **4 cartes** (un mot sur chaque côté de chaque carte) + une 5ᵉ carte en trop. "
    "Autour du carré, sur ses **4 faces extérieures** (haut, droite, bas, gauche), il y a **2 mots** : l'auteur écrit **un indice par face** qui doit faire penser aux **deux mots à la fois** (jamais un mot des cartes). "
    "Clique sur **Mon carré & mes indices**, écris tes 4 indices puis **valide-les**.\n"
    "2️⃣ Quand tout le monde a validé, on résout les carrés **un par un** : les solveurs, avec les 4 indices autour du carré, remettent les cartes à la bonne place et dans la bonne rotation "
    "(🔄 maître des rotations · 🧩 maître des positions · ✅ maître de la validation, rôles tournants). L'auteur ne touche à rien.\n"
    "3️⃣ **1 point par carte verte** (bonne place + bonne rotation), 4 max par carré. Fin quand tous les carrés sont résolus.\n"
    "📖 Détail des règles : `/regles squaretwist`"
)


async def sqt_maj_plateau(p):
    try:
        if p.msg_plateau is not None:
            content, embeds, files = await p.contenu_plateau()
            await p.msg_plateau.edit(content=content, embeds=embeds, attachments=files)
    except discord.HTTPException:
        pass


async def sqt_lancer_carre(p):
    """Démarre la résolution du carré p.k : cartes mélangées, rôles distribués, tout le monde tagué."""
    if p.phase == "indices":
        try:
            if p.msg_indices is not None:
                await p.msg_indices.edit(content=SQT_ANNONCE.format(pings=" ".join(m.mention for m in p.joueurs))
                                         + "\n\n✅ **Tous les indices sont validés : c'est parti !**", view=None)
        except discord.HTTPException:
            pass
    p.phase = "resolution"
    p.slots = sqt_melanger(p.sol())
    p.sel, p.verts, p.main_hote = None, None, False
    pings = " ".join(m.mention for m in p.joueurs)
    content, embeds, files = await p.contenu_plateau()
    p.msg_plateau = await p.channel.send(f"{pings}\n" + content[:1990 - len(pings)], embeds=embeds, files=files, view=SqtResolutionView())
    p.plateau_id = p.msg_plateau.id
    p.sauver()


async def sqt_valider(p):
    p.verts = sqt_verts(p.sol(), p.slots)
    p.scores.append(sum(p.verts))
    p.phase = "debrief"
    p.sel = None
    p.sauver()
    try:
        content, embeds, files = await p.contenu_debrief()
        await p.msg_plateau.edit(content=content, embeds=embeds, attachments=files, view=SqtDebriefView())
    except discord.HTTPException:
        pass


async def sqt_suivant(p):
    try:
        await p.msg_plateau.edit(view=None)
    except discord.HTTPException:
        pass
    if p.k + 1 < len(p.joueurs):
        p.k += 1
        await sqt_lancer_carre(p)
        return
    p.phase = "fin"
    maxi = 4 * len(p.joueurs)
    lignes = [f"{'🟩' * s}{'⬛' * (4 - s)} {m.display_name} : **{s}/4**" for m, s in zip(p.joueurs, p.scores)]
    await p.channel.send(embed=discord.Embed(
        title="🏆 Squaretwist — fin de la partie",
        description=f"Score de l'équipe : **{p.total()} / {maxi}**\n\n" + "\n".join(lignes),
        color=discord.Color.gold()))
    sqt_oublier(p.channel.id)


def sqt_sauvegardes() -> dict:
    try:
        with open(SQT_FICHIER, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def sqt_oublier(channel_id):
    """Fin de partie : on supprime la sauvegarde et on libère le salon."""
    SQT_PARTIES.pop(channel_id, None)
    parties_en_cours.discard(channel_id)
    parties_taches.pop(channel_id, None)
    try:
        with open(SQT_FICHIER, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.pop(str(channel_id), None) is not None:
            tmp = SQT_FICHIER + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, SQT_FICHIER)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass


async def sqt_reprendre(bot_instance):
    """Au démarrage du bot : reprend les parties de Squaretwist en cours."""
    try:
        with open(SQT_FICHIER, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return
    for cid, d in list(data.items()):
        try:
            channel = bot_instance.get_channel(int(cid)) or await bot_instance.fetch_channel(int(cid))
            joueurs = []
            for uid in d["joueurs"]:
                m = channel.guild.get_member(uid)
                if m is None:
                    m = await channel.guild.fetch_member(uid)
                joueurs.append(m)
            p = SqtPartie.depuis_dict(channel, joueurs, d)
            for attr, mid in (("msg_indices", p.indices_id), ("msg_plateau", p.plateau_id)):
                if mid:
                    try:
                        setattr(p, attr, await channel.fetch_message(mid))
                    except Exception:
                        pass
        except Exception as e:
            print(f"⚠️ Partie de Squaretwist non reprise (salon {cid}) : {e}")
            sqt_oublier(int(cid))
            continue
        if channel.id in parties_en_cours:
            continue
        SQT_PARTIES[channel.id] = p
        parties_en_cours.add(channel.id)
        parties_taches[channel.id] = (None, p.hote_id)
        try:
            await channel.send("♻️ **Le bot a redémarré : la partie de Squaretwist reprend là où elle en était.** "
                               + " ".join(m.mention for m in joueurs))
        except discord.HTTPException:
            pass
        if p.phase == "resolution":
            await sqt_maj_plateau(p)
        print(f"♻️ Squaretwist repris dans le salon {cid}")


@bot.tree.command(name="squaretwist", description="🔲 Squaretwist : jeu coopératif de cartes à indices (2 à 10 joueurs)")
@app_commands.describe(role="(Optionnel) un rôle dont tu pourras ajouter tous les membres d'un clic")
async def slash_squaretwist(interaction: discord.Interaction, role: discord.Role = None):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("⛔ À utiliser dans un serveur.", ephemeral=True)
        return
    role_membres = [m for m in (role.members if role else []) if not m.bot]      # raccourci seulement si le lanceur donne un rôle
    if not await reserver_salon(interaction):
        return
    channel = interaction.channel
    lance = False
    try:
        joueurs = await jeu_choisir_joueurs(interaction, "🔲 **Squaretwist**", [], role_membres, 2, 10)
        if joueurs is None:
            return
        random.shuffle(joueurs)
        p = SqtPartie(channel, joueurs, interaction.user.id, sqt_generer(joueurs))
        SQT_PARTIES[channel.id] = p
        lance = True
        p.msg_indices = await channel.send(
            SQT_ANNONCE.format(pings=" ".join(m.mention for m in joueurs)) + "\n\n" + p.texte_indices(), view=SqtIndicesView())
        p.indices_id = p.msg_indices.id
        p.sauver()
        if not SQT_PIL:
            try:
                await interaction.followup.send(
                    "⚠️ **Pillow n'est pas installé** sur le bot : Squaretwist s'affiche en texte (moche) au lieu de l'image. "
                    "Ajoute `Pillow` dans le `requirements.txt` du bot puis redémarre-le.", ephemeral=True)
            except discord.HTTPException:
                pass
    finally:
        if not lance:
            parties_en_cours.discard(channel.id)
            parties_taches.pop(channel.id, None)
# ==========================================================
# 🔟 TOP 10 FOOT — ÉPREUVE RÉSERVÉE AUX ORGAS (/top10, commande cachée, absente de /jeux)
# ==========================================================
# Un thème + une question + une échelle de 1 à 10 (ex. « 1 = phrase cordiale · 10 = phrase très problématique »).
# Chaque joueur reçoit un nombre (tous différents) et écrit UNE phrase qui correspond à ce nombre. Un meneur tiré au sort note
# ensuite chaque phrase des autres (anonymes) de 1 à 10 : un auteur gagne des points quand la note du meneur est proche de son
# vrai nombre, et le meneur gagne 2 × la moyenne des points que ses notes ont rapportés.
T10_FICHIER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "top10_parties.json")
T10_QUESTIONS_FICHIER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "top10_questions.json")
T10_PARTIES = {}                # salon -> partie en cours (en mémoire, recopiée dans T10_FICHIER)
T10_UNITE = 60                  # une « minute » de jeu, en secondes (modifiable pour les tests)
T10_REPRISE_MIN = 60            # après un redémarrage : temps minimum redonné à la phase en cours (secondes)
T10_ATTENTE_SUIVANTE = 300      # secondes d'attente max du bouton « Manche suivante »
T10_MAX_JOUEURS = 10
T10_MAX_CAR = 300               # longueur max d'une phrase

# (thème, question, sens du 1, sens du 10)
T10_QUESTIONS = [
    ("Arbitrage", "L'arbitre vient de t'oublier un penalty évident. Tu lui glisses quoi à la mi-temps ?", "Une phrase très cordiale", "Une phrase qui mérite un rouge direct"),
    ("Arbitrage", "Tu viens de prendre un jaune pour avoir « trop parlé ». Que réponds-tu à l'arbitre ?", "Respect total", "Insulte à peine déguisée"),
    ("Arbitrage", "Tu es l'ARBITRE : un joueur te demande pourquoi tu lui sors un rouge. Tu réponds…", "Diplomate et pédagogue", "Arrogant au possible"),
    ("VAR", "La VAR annule ton but après 4 minutes de check. Ce que tu cries…", "Tu applaudis, fair-play", "Tu veux brûler le stade"),
    ("Conférence de presse", "Après une défaite 5-0, tu prends le micro. Ta première phrase :", "Autocritique pleine d'humilité", "Mauvaise foi absolue"),
    ("Conférence de presse", "Un journaliste te demande si tu as peur du prochain adversaire. Tu réponds :", "Modeste et prudent", "Mégalomane et provocateur"),
    ("Mercato", "Ton club refuse de te laisser partir. Ce que tu dis à ton agent :", "Loyal jusqu'à la mort", "Mercenaire sans aucune honte"),
    ("Mercato", "Ta phrase le jour de ta présentation officielle dans ton nouveau club :", "Très humble", "Mégalomane (« je viens chercher le Ballon d'Or »)"),
    ("Vestiaire", "Le coach te met sur le banc pour la finale. Tu lui dis…", "Je soutiens le groupe", "C'est la guerre"),
    ("Vestiaire", "Ta causerie de mi-temps, tu mènes 0-3 contre toi-même… non, tu PERDS 0-3 :", "Calme et bienveillant", "Sèche-cheveux à pleine puissance"),
    ("Célébration", "Tu marques le but de la victoire. Ce que tu hurles en courant vers la tribune :", "Un merci très sage", "Une provocation qui va faire le tour du monde"),
    ("Tribunes", "Un chant que tu lances contre le club rival :", "Un petit gentil sur leur maillot", "Interdit de stade à vie"),
    ("Penalty", "Avant de tirer le penalty décisif, tu murmures au gardien :", "Bonne chance !", "Une guerre psychologique sans pitié"),
    ("Réseaux sociaux", "Ton tweet juste après avoir raté un but ouvert en finale :", "Humble et sincère", "Un tweet qu'on supprime en 3 minutes"),
    ("Excuses", "Pourquoi tu as raté ta passe ? Ton excuse :", "Parfaitement crédible", "Totalement absurde"),
    ("Excuses", "Pourquoi tu arrives avec 1 h de retard à l'entraînement ?", "Excuse sérieuse et plausible", "Excuse complètement délirante"),
    ("Excuses", "La simulation était évidente. Tu justifies comment ?", "Honnête, tu avoue", "Mauvaise foi digne d'un Oscar"),
    ("Gardien", "Tu viens de prendre un but ridicule. Ce que tu dis à ta défense :", "Un mot gentil pour les encourager", "Une humiliation publique"),
    ("Commentateur", "Phrase du commentateur quand le joueur rate un contrôle facile :", "Très poli et indulgent", "Beaucoup trop honnête"),
    ("Tacle", "Tu viens de faucher un adversaire. Tu t'excuses comment ?", "Sincèrement désolé", "Pas du tout désolé"),
    ("Échange de maillots", "Ce que tu dis à l'adversaire en échangeant les maillots :", "Respect et admiration", "Un clash assumé"),
    ("Ballon d'Or", "Ton discours de remerciement sur scène :", "Humilité totale", "Narcissisme total"),
    ("Président", "Le président vire l'entraîneur. Sa phrase aux journalistes :", "Remerciements émus", "Humiliation publique"),
    ("Prime de match", "Avant la finale, tu demandes ça à ton président :", "Une demande raisonnable", "Une prime démesurée, voire ridicule"),
    ("Retrouvailles", "Tu retrouves ton ancien club en match. Ce que tu dis à tes anciens coéquipiers :", "Nostalgique et tendre", "Revanchard et venimeux"),
    ("Au bar", "Ton pote supporter du club rival vient de perdre le derby. Tu lui dis :", "Je te console gentiment", "Je l'enfonce sans pitié"),
    ("Ramasseur de balles", "Le ramasseur de balles traîne alors que tu mènes de 0 but. Tu lui dis :", "Très poli", "Presque menaçant"),
    ("Soirée d'avant-derby", "Excuse pour ta sortie nocturne la veille du derby :", "Plausible", "Totalement inventée"),
    ("Pelouse", "Tu glisses 3 fois de suite sur la pelouse. Tu en dis quoi à l'intendant ?", "Je comprends, ce n'est pas facile", "Je veux sa tête"),
    ("Sélection", "Le sélectionneur ne te prend pas pour la Coupe du monde. Ta réaction :", "Je soutiens l'équipe", "Je démolis le sélectionneur"),
    ("Supporters", "Les supporters te sifflent à ton entrée en jeu. Tu leur réponds :", "Je les remercie de leur passion", "Je leur fais comprendre ce que j'en pense"),
    ("Dimanche matin", "Tu es le pire joueur de ton équipe amateur. Ce que tu dis à ceux qui te critiquent :", "Je promets de progresser", "Je prends la grosse tête"),
]
T10_THEMES_GEMINI = [
    "l'arbitrage, la VAR et les décisions contestées", "les conférences de presse et interviews d'après-match", "les vestiaires et les causeries du coach",
    "le mercato et les agents", "les supporters, les tribunes et les chants", "les réseaux sociaux des footballeurs",
    "les excuses invraisemblables des joueurs", "les célébrations de but et les provocations", "le football amateur du dimanche matin",
    "les commentateurs, les consultants et les plateaux télé", "les présidents de club et leurs coups de sang", "les gardiens, les penalties et la pression",
]


def top10_cache():
    d = _json_lire(T10_QUESTIONS_FICHIER, {})
    return d if isinstance(d, dict) else {}


def top10_pool():
    vu, pool = set(), []
    gem = [tuple(q) for q in top10_cache().get("gemini", []) if isinstance(q, list) and len(q) == 4]
    for q in list(T10_QUESTIONS) + gem:
        if q[1].lower() not in vu:
            vu.add(q[1].lower()); pool.append(q)
    return pool


def top10_non_vues():
    """Questions jamais posées ; quand tout est épuisé, l'historique est remis à zéro."""
    vues = set(top10_cache().get("vues", []))
    pool = top10_pool()
    frais = [q for q in pool if q[1] not in vues]
    if len(frais) < 1:
        c = top10_cache(); c["vues"] = []; _json_ecrire(T10_QUESTIONS_FICHIER, c)
        frais = pool
    return frais


def top10_marquer_vue(question: str):
    c = top10_cache()
    c["vues"] = list(dict.fromkeys(list(c.get("vues", [])) + [question]))
    _json_ecrire(T10_QUESTIONS_FICHIER, c)


async def top10_enrichir(nb=15):
    """Demande à Gemini de nouvelles questions drôles (thème tiré au hasard) et les garde en mémoire. Renvoie le nombre ajouté."""
    if not GEMINI_API_KEY:
        return 0
    theme = random.choice(T10_THEMES_GEMINI)
    deja = random.sample([q[1] for q in top10_pool()], min(25, len(top10_pool())))
    prompt = (
        f"Tu crées des questions pour un jeu « Top 10 » entre amis sur le football, sur le thème : {theme}.\n"
        f"Donne {nb} questions DRÔLES. Une question demande à un joueur d'écrire UNE phrase qu'un footballeur (ou un arbitre, coach, supporter, "
        "président…) pourrait dire dans une situation précise et amusante. Chaque question vient avec une ÉCHELLE de 1 à 10 adaptée : "
        "ce que veut dire 1 et ce que veut dire 10 (ex. « 1 = phrase très cordiale », « 10 = phrase qui mérite un rouge direct »). "
        "L'échelle doit pousser à des réponses drôles et très différentes les unes des autres (on doit pouvoir écrire 10 phrases distinctes).\n"
        "Ne répète pas ces questions déjà utilisées : " + " | ".join(deja) + "\n"
        'Réponds uniquement en JSON : [{"theme": "Arbitrage", "question": "…", "bas": "sens du 1", "haut": "sens du 10"}, ...]'
    )
    try:
        data = await gemini_json(prompt, temperature=0.95)
    except Exception as e:
        print(f"⚠️ Gemini (top10) : {e}")
        return 0
    connus = {q[1].lower() for q in top10_pool()}
    c = top10_cache()
    liste = [list(q) for q in c.get("gemini", [])]
    ajoutes = 0
    for it in data if isinstance(data, list) else []:
        try:
            q = [str(it["theme"]).strip()[:40], str(it["question"]).strip(), str(it["bas"]).strip(), str(it["haut"]).strip()]
        except (KeyError, TypeError):
            continue
        if all(q) and 15 <= len(q[1]) <= 200 and len(q[2]) <= 80 and len(q[3]) <= 80 and q[1].lower() not in connus:
            liste.append(q); connus.add(q[1].lower()); ajoutes += 1
    if ajoutes:
        c["gemini"] = liste
        _json_ecrire(T10_QUESTIONS_FICHIER, c)
    return ajoutes


# ---------- calcul des points ----------
def top10_points_ecart(d: int) -> int:
    """Points qu'une note rapporte à l'AUTEUR de la phrase selon l'écart avec son vrai nombre : exact +10, 1 d'écart +5, 2 → 0, 3 → −5, 4 ou plus → −10."""
    return 10 if d == 0 else 5 if d == 1 else 0 if d == 2 else -5 if d == 3 else -10


def top10_calculer_notes(vrais: dict, notes: dict):
    """`vrais` : {auteur: vrai nombre} des joueurs ayant écrit ; `notes` : {noteur: {auteur: note}}.
    Renvoie (recues {auteur: [(noteur, note, points)]}, pts_auteur {auteur: somme}, pts_noteur {noteur: 2 × moyenne arrondie au supérieur})."""
    recues = {a: [] for a in vrais}
    par_noteur = {}
    for r, ns in notes.items():
        if r not in vrais:
            continue
        for a, note in ns.items():
            if a == r or a not in vrais or not isinstance(note, int) or not 1 <= note <= 10:
                continue
            pts = top10_points_ecart(abs(note - vrais[a]))
            recues[a].append((r, note, pts))
            par_noteur.setdefault(r, []).append(pts)
    pts_auteur = {a: sum(p for _, _, p in l) for a, l in recues.items()}
    pts_noteur = {r: top10_score_noteur(l) for r, l in par_noteur.items()}
    return recues, pts_auteur, pts_noteur


def top10_score_noteur(points: list) -> int:
    """Celui qui note gagne 2 × la moyenne des points que ses notes ont rapportés (arrondi au supérieur)."""
    return -((-2 * sum(points)) // len(points)) if points else 0


def top10_lettre(i: int) -> str:
    return "ABCDEFGHIJ"[i]


def top10_meneurs(eligibles: list) -> list:
    """Chaque meneur possible mène exactement 2 fois : deux tirages complets, sans même meneur deux manches de suite."""
    a = list(eligibles); random.shuffle(a)
    for _ in range(100):
        b = list(eligibles); random.shuffle(b)
        if len(eligibles) < 2 or b[0] != a[-1]:
            return a + b
    return a + b


# ---------- sauvegarde ----------
def top10_charger_tout() -> dict:
    try:
        with open(T10_FICHIER, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def top10_ecrire_tout(data: dict):
    try:
        tmp = T10_FICHIER + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, T10_FICHIER)
    except OSError as e:
        print(f"⚠️ Impossible de sauvegarder la partie de Top 10 : {e}")


def top10_oublier(channel_id: int):
    data = top10_charger_tout()
    if data.pop(str(channel_id), None) is not None:
        top10_ecrire_tout(data)


def top10_sauvegardes() -> dict:
    return top10_charger_tout()


class Top10Partie:
    """État d'une partie de Top 10, recopié dans un fichier à chaque changement (elle survit à un redémarrage du bot)."""
    def __init__(self, channel, joueurs, exclus, meneurs, t_phrase, t_note, lanceur_id):
        self.channel = channel
        self.joueurs = joueurs                  # membres
        self.exclus = set(exclus)               # ids qui ne peuvent pas être meneurs
        self.meneurs = list(meneurs)            # ids, un par manche
        self.nb_manches = len(self.meneurs)
        self.t_phrase, self.t_note = t_phrase, t_note
        self.lanceur_id = lanceur_id
        self.rang = 0                           # index de la manche en cours
        self.totaux = {m.id: 0 for m in joueurs}
        self.manche = None                      # dict de la manche en cours (voir top10_nouvelle_manche)
        self.historique = {}                    # uid -> nombres reçus aux manches précédentes
        self.questions = []                     # une question par manche : [thème, question, bas, haut]
        self.panel = None                       # message public de la phase en cours
        self.evt = asyncio.Event()              # tous les joueurs ont écrit
        self.notes_evt = asyncio.Event()        # tous les joueurs ont validé leurs notes

    def par_id(self):
        return {m.id: m for m in self.joueurs}

    def vers_dict(self) -> dict:
        m = self.manche
        manche = None
        if m is not None:
            manche = {"phase": m["phase"], "fin": m["fin"], "panel_id": m.get("panel_id"), "notes_id": m.get("notes_id"),
                      "nombres": {str(u): n for u, n in m["nombres"].items()}, "phrases": {str(u): s for u, s in m["phrases"].items()},
                      "melange": m["melange"], "notes": {str(r): {str(a): n for a, n in ns.items()} for r, ns in m["notes"].items()},
                      "valides": m["valides"], "retards": m.get("retards", []), "retards_note": m.get("retards_note", [])}
        return {"channel": self.channel.id, "guild": getattr(getattr(self.channel, "guild", None), "id", None), "lanceur": self.lanceur_id,
                "joueurs": [j.id for j in self.joueurs], "exclus": sorted(self.exclus), "meneurs": self.meneurs,
                "t_phrase": self.t_phrase, "t_note": self.t_note, "rang": self.rang, "questions": self.questions,
                "totaux": {str(u): p for u, p in self.totaux.items()}, "manche": manche,
                "historique": {str(u): h for u, h in self.historique.items()}}

    def sauver(self):
        data = top10_charger_tout()
        data[str(self.channel.id)] = self.vers_dict()
        top10_ecrire_tout(data)

    @classmethod
    def depuis_dict(cls, channel, joueurs, d):
        p = cls(channel, joueurs, d["exclus"], d["meneurs"], d["t_phrase"], d["t_note"], d["lanceur"])
        p.rang, p.questions = d["rang"], d["questions"]
        p.historique = {int(u): list(h) for u, h in d.get("historique", {}).items()}
        p.totaux = {m.id: d["totaux"].get(str(m.id), 0) for m in joueurs}
        m = d.get("manche")
        if m:
            p.manche = {"phase": m["phase"], "fin": m["fin"], "panel_id": m.get("panel_id"), "notes_id": m.get("notes_id"),
                        "nombres": {int(u): n for u, n in m["nombres"].items()}, "phrases": {int(u): s for u, s in m["phrases"].items()},
                        "melange": list(m["melange"]),
                        "notes": {int(r): {int(a): n for a, n in ns.items()} for r, ns in m["notes"].items()}, "valides": list(m["valides"]),
                        "retards": list(m.get("retards", [])), "retards_note": list(m.get("retards_note", []))}
        return p

    def question(self):
        return self.questions[self.rang]

    def meneur_id(self):
        return self.meneurs[self.rang]


def top10_tirer_nombres(ids: list, historique: dict) -> dict:
    """Un nombre différent (1 à 10) par joueur, en évitant qu'un joueur retombe sur ceux qu'il a eus aux manches précédentes."""
    meilleur, score_min = None, None
    for _ in range(300):
        tirage = dict(zip(ids, random.sample(range(1, 11), len(ids))))
        # pénalité : même nombre que la manche d'avant = très mal, que 2 manches avant = mal
        score = sum((100 if h[-1:] == [tirage[u]] else 0) + (10 if tirage[u] in h[-3:] else 0) for u in ids for h in [historique.get(u, [])])
        if score_min is None or score < score_min:
            meilleur, score_min = tirage, score
            if score == 0:
                break
    return meilleur


def top10_nouvelle_manche(partie):
    """Tire un nombre différent (1 à 10) pour chaque joueur, variés d'une manche à l'autre."""
    nombres = top10_tirer_nombres([j.id for j in partie.joueurs], partie.historique)
    for u, n in nombres.items():
        partie.historique.setdefault(u, []).append(n)
    return {"phase": "ecriture", "fin": 0.0, "panel_id": None, "notes_id": None, "nombres": nombres, "phrases": {}, "melange": [], "notes": {}, "valides": [],
            "retards": [], "retards_note": []}


# ---------- phase 1 : chacun écrit sa phrase ----------
class T10PhraseModal(discord.ui.Modal):
    def __init__(self, partie, uid):
        n = partie.manche["nombres"][uid]
        super().__init__(title=f"Ton nombre : {n} / 10"[:45])
        self.partie, self.uid = partie, uid
        theme, question, bas, haut = partie.question()
        # champ d'information (texte prérempli, ignoré à l'envoi) : la question et l'échelle sont dans la boîte elle-même
        self.info = discord.ui.TextInput(label="Question et échelle (ne pas modifier)", style=discord.TextStyle.paragraph, required=False,
                                         default=f"{question}\n\n1 = {bas}\n10 = {haut}\n\n>>> TON NOMBRE : {n} <<<", max_length=1000)
        self.add_item(self.info)
        self.phrase = discord.ui.TextInput(label=f"Ta phrase pour le {n} / 10 (sans ton nombre)"[:45], style=discord.TextStyle.paragraph,
                                           default=partie.manche["phrases"].get(uid), placeholder="Écris ta phrase ici…",
                                           max_length=T10_MAX_CAR, min_length=3, required=True)
        self.add_item(self.phrase)

    async def on_submit(self, interaction: discord.Interaction):
        p = self.partie
        if T10_PARTIES.get(p.channel.id) is not p or p.manche is None or p.manche["phase"] != "ecriture":
            await interaction.response.send_message("⌛ Cette manche n'accepte plus de phrases.", ephemeral=True)
            return
        texte = " ".join(str(self.phrase.value).split()).replace("`", "'")
        mon_nombre = p.manche["nombres"][self.uid]
        if re.search(rf"(?<!\d){mon_nombre}(?!\d)", texte):
            await interaction.response.send_message(f"❌ Tu as écrit ton nombre (**{mon_nombre}**) dans ta phrase : on ne doit pas le deviner en le lisant ! Réécris-la sans ce chiffre (les autres chiffres sont permis).", ephemeral=True)
            return
        p.manche["phrases"][self.uid] = texte
        p.sauver()
        if len(p.manche["phrases"]) >= len(p.manche["nombres"]):
            p.evt.set()
        await interaction.response.send_message(f"✅ Phrase enregistrée : « {texte} »\n*(tu peux la modifier tant que le temps n'est pas écoulé : reclique sur le bouton)*", ephemeral=True)
        await top10_maj_panel(p)


async def top10_maj_panel(partie):
    if partie.panel is None or partie.manche is None or partie.manche["phase"] != "ecriture":
        return
    try:
        await partie.panel.edit(content=top10_texte_panel(partie))
    except discord.HTTPException:
        pass


def top10_texte_panel(partie) -> str:
    m = partie.manche
    lignes = [f"{'✅' if j.id in m['phrases'] else '⏳'} {j.display_name}" for j in partie.joueurs]
    return (f"🔟 **Manche {partie.rang + 1}/{partie.nb_manches}**\n"
            f"✍️ **Phrases reçues : {len(m['phrases'])}/{len(m['nombres'])}**\n" + "\n".join(lignes))


def top10_embed_question(partie):
    theme, question, bas, haut = partie.question()
    e = discord.Embed(title=f"🔟 {theme}", description=f"**{question}**", color=discord.Color.orange())
    e.add_field(name="📏 L'échelle", value=f"**1** = {bas}\n**10** = {haut}", inline=False)
    e.add_field(name="🎲 Comment jouer",
                value=("Clique sur **Écrire ma phrase** : je te donne **ton nombre** (le tien seulement, tous sont différents). "
                       "Écris **une phrase** qui correspond à ce nombre sur l'échelle, **sans écrire ton nombre** (les autres chiffres sont permis). "
                       "Ensuite un **meneur** (tu ne sais pas qui : il est révélé après l'écriture, et il écrit aussi une phrase) **note chaque phrase de 1 à 10** : plus sa note est proche de ton vrai nombre, plus tu gagnes de points !"), inline=False)
    return e


class T10PhraseView(View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Écrire ma phrase", emoji="✍️", style=discord.ButtonStyle.primary, custom_id="t10:phrase")
    async def bouton_phrase(self, interaction: discord.Interaction, button):
        p = T10_PARTIES.get(interaction.channel.id)
        if p is None or p.manche is None:
            await interaction.response.send_message("ℹ️ Ce jeu n'est plus actif (le bot a redémarré ou la partie est finie).", ephemeral=True)
            return
        if p.manche["phase"] != "ecriture":
            await interaction.response.send_message("⌛ Le temps pour écrire est écoulé.", ephemeral=True)
            return
        if interaction.user.id not in p.manche["nombres"]:
            await interaction.response.send_message("⛔ Tu ne joues pas dans cette partie.", ephemeral=True)
            return
        await interaction.response.send_modal(T10PhraseModal(p, interaction.user.id))


# ---------- phase 2 : tout le monde note les phrases des autres ----------
def top10_embed_phrases(partie):
    m = partie.manche
    theme, question, bas, haut = partie.question()
    par = partie.par_id()
    lignes = [f"**{top10_lettre(i)}.** « {m['phrases'][u]} »" for i, u in enumerate(m["melange"])]
    e = discord.Embed(title=f"🔟 {theme} — les phrases (anonymes)", description=f"**{question}**\n\n" + "\n".join(lignes), color=discord.Color.blurple())
    e.add_field(name="📏 L'échelle", value=f"**1** = {bas}\n**10** = {haut}", inline=False)
    e.add_field(name="🎤 Le meneur", value=f"{par[partie.meneur_id()].mention}, donne une note de **1 à 10** à chaque phrase **sauf la tienne**, puis valide.", inline=False)
    return e


def top10_texte_notation(partie) -> str:
    par = partie.par_id()
    return f"🎤 {par[partie.meneur_id()].mention}, c'est à toi de noter les phrases ! (⏳ {partie.t_note} min)"


class T10NoteView(View):
    """Panneau privé d'un joueur : les phrases des autres une à une, avec les boutons 1 à 10."""
    def __init__(self, partie, uid):
        super().__init__(timeout=900)
        self.partie, self.uid = partie, uid
        m = partie.manche
        self.cibles = [u for u in m["melange"] if u != uid]
        deja = m["notes"].get(uid, {})
        self.pos = next((k for k, u in enumerate(self.cibles) if u not in deja), len(self.cibles) - 1)
        self.construire()

    def actif(self) -> bool:
        p = self.partie
        return T10_PARTIES.get(p.channel.id) is p and p.manche is not None and p.manche["phase"] == "notation"

    def mes_notes(self) -> dict:
        return self.partie.manche["notes"].get(self.uid, {})

    def texte(self) -> str:
        p, m = self.partie, self.partie.manche
        theme, question, bas, haut = p.question()
        cible = self.cibles[self.pos]
        lettre = {u: top10_lettre(i) for i, u in enumerate(m["melange"])}
        mes = self.mes_notes()
        recap = " · ".join(f"{lettre[u]} : **{mes[u]}**" if u in mes else f"{lettre[u]} : –" for u in self.cibles)
        note = mes.get(cible)
        valide = self.uid in m["valides"]
        return (f"⭐ **{question}**\n📏 **1** = {bas} · **10** = {haut}\n\n"
                f"**Phrase {lettre[cible]}** ({self.pos + 1}/{len(self.cibles)}) :\n> « {m['phrases'][cible]} »\n\n"
                f"👉 Quelle note de 1 à 10 correspond à cette phrase ?" + (f"  *(ta note : **{note}**)*" if note else "") + f"\n\n"
                f"Tes notes : {recap}" + ("\n✅ *Tes notes sont validées (tu peux encore les modifier jusqu'à la fin du temps).*" if valide else ""))

    def construire(self):
        self.clear_items()
        m = self.partie.manche
        courante = self.mes_notes().get(self.cibles[self.pos])
        for n in range(1, 11):
            b = Button(label=str(n), style=discord.ButtonStyle.success if courante == n else discord.ButtonStyle.primary, row=(n - 1) // 5)
            b.callback = self.noter(n)
            self.add_item(b)
        prec = Button(label="Précédente", emoji="◀️", style=discord.ButtonStyle.secondary, row=2, disabled=self.pos == 0)
        prec.callback = self.precedente
        self.add_item(prec)
        suiv = Button(label="Suivante", emoji="▶️", style=discord.ButtonStyle.secondary, row=2, disabled=self.pos >= len(self.cibles) - 1)
        suiv.callback = self.suivante
        self.add_item(suiv)
        complet = all(u in self.mes_notes() for u in self.cibles)
        fin = Button(label="Valider mes notes", emoji="✅", style=discord.ButtonStyle.success, row=2, disabled=not complet)
        fin.callback = self.valider
        self.add_item(fin)

    def noter(self, n):
        async def cb(interaction: discord.Interaction):
            if not self.actif():
                await interaction.response.send_message("⌛ La notation est terminée.", ephemeral=True)
                return
            m = self.partie.manche
            m["notes"].setdefault(self.uid, {})[self.cibles[self.pos]] = n
            self.partie.sauver()
            if self.pos < len(self.cibles) - 1:
                self.pos += 1
            self.construire()
            await interaction.response.edit_message(content=self.texte(), view=self)
        return cb

    async def precedente(self, interaction: discord.Interaction):
        self.pos = max(0, self.pos - 1)
        self.construire()
        await interaction.response.edit_message(content=self.texte(), view=self)

    async def suivante(self, interaction: discord.Interaction):
        self.pos = min(len(self.cibles) - 1, self.pos + 1)
        self.construire()
        await interaction.response.edit_message(content=self.texte(), view=self)

    async def valider(self, interaction: discord.Interaction):
        if not self.actif():
            await interaction.response.send_message("⌛ La notation est terminée.", ephemeral=True)
            return
        p, m = self.partie, self.partie.manche
        if not all(u in self.mes_notes() for u in self.cibles):
            await interaction.response.send_message("⛔ Il reste des phrases sans note.", ephemeral=True)
            return
        if self.uid not in m["valides"]:
            m["valides"].append(self.uid)
            p.sauver()
        p.notes_evt.set()
        await interaction.response.edit_message(content="✅ **Notes envoyées !** Révélation…", view=None)


class T10NoterView(View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Noter les phrases (meneur)", emoji="⭐", style=discord.ButtonStyle.success, custom_id="t10:noter")
    async def bouton_noter(self, interaction: discord.Interaction, button):
        p = T10_PARTIES.get(interaction.channel.id)
        if p is None or p.manche is None or p.manche["phase"] != "notation":
            await interaction.response.send_message("ℹ️ Plus de notation en cours ici (le bot a redémarré ou la manche est finie).", ephemeral=True)
            return
        if interaction.user.id != p.meneur_id():
            await interaction.response.send_message("⛔ Seul le meneur de cette manche note les phrases.", ephemeral=True)
            return
        vue = T10NoteView(p, interaction.user.id)
        await interaction.response.send_message(vue.texte(), view=vue, ephemeral=True)


# ---------- déroulement ----------
async def top10_attendre(evt, fin):
    try:
        await asyncio.wait_for(evt.wait(), timeout=max(0.0, fin - time.time()))
    except asyncio.TimeoutError:
        pass


async def top10_retirer_vue(msg):
    try:
        if msg is not None:
            await msg.edit(view=None)
    except discord.HTTPException:
        pass


async def top10_manche(partie, reprise=False):
    channel, par = partie.channel, partie.par_id()
    m = partie.manche

    # --- écriture ---
    if m["phase"] == "ecriture":
        partie.panel = None
        if reprise and m.get("panel_id"):
            try:
                partie.panel = await channel.fetch_message(m["panel_id"])
            except Exception:
                partie.panel = None
        if partie.panel is None:
            partie.panel = await channel.send(content=top10_texte_panel(partie), embed=top10_embed_question(partie), view=T10PhraseView())
            m["panel_id"] = partie.panel.id
            m["fin"] = time.time() + partie.t_phrase * T10_UNITE
        else:
            await channel.send("♻️ La manche reprend : clique sur **Écrire ma phrase** (tes phrases déjà écrites sont conservées).")
            m["fin"] = max(m["fin"], time.time() + T10_REPRISE_MIN)
        partie.evt = asyncio.Event()
        if len(m["phrases"]) >= len(m["nombres"]):
            partie.evt.set()
        partie.sauver()

        def manquants_ecriture():
            return [par[u] for u in m["nombres"] if u not in m["phrases"]]

        async def avertir_e(liste):
            await channel.send(f"⏰ **Plus qu'1 minute** pour écrire ta phrase : {' '.join(x.mention for x in liste)}\n"
                               f"Passé ce délai : **−{JEU_MALUS_RETARD} pts** de malus (la manche n'est pas annulée).")

        async def penaliser_e(liste):
            neufs = [x for x in liste if x.id not in m["retards"]]
            for x in neufs:
                m["retards"].append(x.id)
                partie.totaux[x.id] = partie.totaux.get(x.id, 0) - JEU_MALUS_RETARD
            partie.sauver()
            if neufs:
                await channel.send(f"⏰ **Temps écoulé !** Malus de **−{JEU_MALUS_RETARD} pts** pour {' '.join(x.mention for x in neufs)}.\n"
                                   f"La manche n'est pas annulée : on vous attend, écrivez votre phrase (`/arreter_jeu` pour un orga si quelqu'un a disparu).")

        async def relancer_e(liste):
            await channel.send(f"⌛ On attend toujours la phrase de {' '.join(x.mention for x in liste)}.")

        await jeu_attendre_strict(partie.evt, m["fin"], T10_UNITE, manquants_ecriture, avertir_e, penaliser_e, relancer_e)
        m["phase"] = "notation"
        await top10_retirer_vue(partie.panel)
        participants = list(m["nombres"])
        random.shuffle(participants)
        m["melange"], m["notes"], m["valides"], m["fin"], m["notes_id"] = participants, {}, [], 0.0, None
        partie.sauver()

    # --- notation par tous les joueurs ---
    if m["phase"] == "notation":
        msg = None
        if reprise and m.get("notes_id"):
            try:
                msg = await channel.fetch_message(m["notes_id"])
            except Exception:
                msg = None
        if msg is None:
            msg = await channel.send(content=top10_texte_notation(partie), embed=top10_embed_phrases(partie), view=T10NoterView())
            m["notes_id"] = msg.id
            m["fin"] = time.time() + partie.t_note * T10_UNITE
        else:
            await channel.send(f"♻️ {par[partie.meneur_id()].mention}, la manche reprend : clique à nouveau sur **Noter les phrases** (tes notes déjà données sont conservées).")
            m["fin"] = max(m["fin"], time.time() + T10_REPRISE_MIN)
        partie.panel = msg
        partie.notes_evt = asyncio.Event()
        if m["valides"]:
            partie.notes_evt.set()
        partie.sauver()
        meneur_m = par[partie.meneur_id()]

        def manquants_note():
            return [] if m["valides"] else [meneur_m]

        async def avertir_n(liste):
            await channel.send(f"⏰ {meneur_m.mention}, **plus qu'1 minute** pour valider tes notes ! Passé ce délai : **−{JEU_MALUS_RETARD} pts** de malus.")

        async def penaliser_n(liste):
            if liste and meneur_m.id not in m["retards_note"]:
                m["retards_note"].append(meneur_m.id)
                partie.totaux[meneur_m.id] = partie.totaux.get(meneur_m.id, 0) - JEU_MALUS_RETARD
                partie.sauver()
                await channel.send(f"⏰ **Temps écoulé !** Malus de **−{JEU_MALUS_RETARD} pts** pour {meneur_m.mention}.\n"
                                   f"La manche n'est pas annulée : on t'attend, clique sur **Noter les phrases** (`/arreter_jeu` pour un orga si besoin).")

        async def relancer_n(liste):
            await channel.send(f"⌛ On attend toujours les notes de {meneur_m.mention}.")

        await jeu_attendre_strict(partie.notes_evt, m["fin"], T10_UNITE, manquants_note, avertir_n, penaliser_n, relancer_n)
        await top10_retirer_vue(msg)
        m["phase"] = "revele"

    # --- révélation et points ---
    if m["phase"] == "revele":
        vrais = {u: m["nombres"][u] for u in m["melange"]}
        recues, pts_auteur, pts_noteur = top10_calculer_notes(vrais, m["notes"])
        theme, question, bas, haut = partie.question()
        lettre = {u: top10_lettre(i) for i, u in enumerate(m["melange"])}
        ordre = sorted(vrais, key=lambda u: vrais[u])
        meneur = par[partie.meneur_id()]
        notes_m = m["notes"].get(meneur.id, {})
        lignes = []
        for u in ordre:
            if u == meneur.id:
                lignes.append(f"**{vrais[u]}** · {lettre[u]}. « {m['phrases'][u]} » — {par[u].mention} *(meneur : phrase non notée)*")
            else:
                lignes.append(f"**{vrais[u]}** · {lettre[u]}. « {m['phrases'][u]} » — {par[u].mention}\n"
                              f"> 📝 note du meneur : **{notes_m.get(u, '–')}** → **{pts_auteur[u]:+d} pts**")
                partie.totaux[u] = partie.totaux.get(u, 0) + pts_auteur[u]
        partie.totaux[meneur.id] = partie.totaux.get(meneur.id, 0) + pts_noteur.get(meneur.id, 0)
        lignes.append("")
        lignes.append(f"🎤 **Meneur : {meneur.display_name}** → 2 × la moyenne des points de ses notes = **{pts_noteur.get(meneur.id, 0):+d} pts**")
        retardataires = [par[u].display_name for u in m.get("retards", []) if u in par]
        if retardataires:
            lignes.append(f"⏰ Phrase hors délai : {', '.join(retardataires)} (**−{JEU_MALUS_RETARD} pts** chacun)")
        if m.get("retards_note"):
            lignes.append(f"⏰ Notes hors délai : {meneur.display_name} (**−{JEU_MALUS_RETARD} pts**)")
        blocs, cur = [], ""
        for l in lignes:
            if cur and len(cur) + len(l) + 1 > 3500:
                blocs.append(cur); cur = ""
            cur += l + "\n"
        blocs.append(cur)
        titre = f"🔟 Résultat — manche {partie.rang + 1}/{partie.nb_manches} · {theme}"
        for k, bloc in enumerate(blocs):
            await channel.send(embed=discord.Embed(title=titre if k == 0 else None,
                                                   description=("**Les vrais nombres (du plus bas au plus haut) :**\n" if k == 0 else "") + bloc,
                                                   color=discord.Color.green()))
        m["phase"] = "fini"


async def top10_derouler(partie, reprise=False):
    channel = partie.channel
    par = partie.par_id()
    total = partie.nb_manches
    premiere = True
    while partie.rang < total:
        if partie.manche is None:
            if not premiere:
                await asyncio.sleep(2)
            partie.manche = top10_nouvelle_manche(partie)
            top10_marquer_vue(partie.question()[1])
            partie.sauver()
        await top10_manche(partie, reprise and premiere)
        premiere = False
        partie.manche = None
        partie.rang += 1
        partie.sauver()
        if partie.rang < total:
            vue = ChiffresSuivantView(partie.lanceur_id)
            msg = await channel.send("➡️ Quand tout le monde a vu les résultats, clique pour lancer la manche suivante.", view=vue)
            try:
                await asyncio.wait_for(vue.event.wait(), timeout=T10_ATTENTE_SUIVANTE)
            except asyncio.TimeoutError:
                await top10_retirer_vue(msg)

    medailles = ["🥇", "🥈", "🥉"]
    classement = sorted(partie.totaux.items(), key=lambda x: x[1], reverse=True)
    lignes = [f"{medailles[i] if i < 3 else '▫️'} {par[uid].mention} — **{pts}** pt(s)" for i, (uid, pts) in enumerate(classement)]
    await channel.send(embed=discord.Embed(title="🏆 Classement final — Top 10 foot",
                                           description="Total = points de joueur + points de meneur.\n\n" + "\n".join(lignes), color=discord.Color.gold()))
    top10_oublier(channel.id)


async def top10_executer(partie, reprise=False):
    channel = partie.channel
    T10_PARTIES[channel.id] = partie
    try:
        await top10_derouler(partie, reprise)
    finally:
        # (la sauvegarde n'est PAS effacée ici : un redémarrage du bot interrompt la tâche et la partie doit pouvoir reprendre)
        if T10_PARTIES.get(channel.id) is partie:
            T10_PARTIES.pop(channel.id, None)
        parties_en_cours.discard(channel.id)
        parties_taches.pop(channel.id, None)


_top10_reprise_faite = False


async def top10_reprendre(bot_instance):
    """Au démarrage du bot : relance les parties de Top 10 qui étaient en cours."""
    global _top10_reprise_faite
    if _top10_reprise_faite:
        return
    _top10_reprise_faite = True
    for cid, d in list(top10_charger_tout().items()):
        try:
            channel = bot_instance.get_channel(int(cid)) or await bot_instance.fetch_channel(int(cid))
            joueurs = []
            for uid in d["joueurs"]:
                mb = channel.guild.get_member(uid)
                if mb is None:
                    try:
                        mb = await channel.guild.fetch_member(uid)
                    except Exception:
                        mb = None
                if mb is not None:
                    joueurs.append(mb)
            if len(joueurs) != len(d["joueurs"]):
                raise RuntimeError("joueurs introuvables")
            partie = Top10Partie.depuis_dict(channel, joueurs, d)
        except Exception as e:
            print(f"⚠️ Partie de Top 10 non reprise (salon {cid}) : {e}")
            top10_oublier(int(cid))
            continue
        if channel.id in parties_en_cours:
            continue
        parties_en_cours.add(channel.id)
        try:
            await channel.send("♻️ **Le bot a redémarré : le Top 10 reprend là où il en était.**\n" + " ".join(j.mention for j in joueurs))
        except discord.HTTPException:
            pass
        tache = asyncio.create_task(top10_executer(partie, reprise=True))
        parties_taches[channel.id] = (tache, d["lanceur"])
        print(f"♻️ Top 10 repris dans le salon {cid}")


@bot.tree.command(name="top10", description="Top 10 foot (organisateurs uniquement)")
@app_commands.default_permissions(manage_messages=True)
@app_commands.guild_only()
@app_commands.describe(
    role="(Optionnel) un rôle dont tu pourras ajouter tous les membres d'un clic",
    pas_meneur_1="(Optionnel) un joueur qui ne pourra pas être meneur",
    pas_meneur_2="(Optionnel) un autre joueur qui ne pourra pas être meneur",
    pas_meneur_3="(Optionnel) un autre joueur qui ne pourra pas être meneur",
    temps_phrase="Minutes laissées pour écrire sa phrase (défaut : 4)",
    temps_notation="Minutes laissées au meneur pour noter (défaut : 4)"
)
async def slash_top10(
    interaction: discord.Interaction,
    role: discord.Role = None,
    pas_meneur_1: discord.Member = None,
    pas_meneur_2: discord.Member = None,
    pas_meneur_3: discord.Member = None,
    temps_phrase: app_commands.Range[int, 1, 15] = 4,
    temps_notation: app_commands.Range[int, 1, 15] = 4
):
    # Commande réservée aux orgas : aux autres on ne dévoile rien.
    if not is_staff(interaction.user):
        await interaction.response.send_message("⛔ Tu n'as pas la permission d'utiliser cette commande.", ephemeral=True)
        return
    role_membres = [m for m in (role.members if role else []) if not m.bot]
    if not await reserver_salon(interaction):
        return

    channel = interaction.channel
    partie = None
    try:
        joueurs = await jeu_choisir_joueurs(interaction, "🔟 **Top 10 foot**", [], role_membres, 3, T10_MAX_JOUEURS)
        if joueurs is None:
            return
        exclus = {m.id for m in (pas_meneur_1, pas_meneur_2, pas_meneur_3) if m is not None} & {j.id for j in joueurs}
        eligibles = [j.id for j in joueurs if j.id not in exclus]
        if len(eligibles) < 2:
            await channel.send("⛔ Il faut au moins **2 joueurs** qui peuvent être meneur : la partie est annulée.")
            return
        random.shuffle(joueurs)
        meneurs = top10_meneurs(eligibles)
        # assez de questions fraîches pour toute la partie : on en demande à Gemini si besoin
        if len(top10_non_vues()) < len(meneurs) + 10:
            try:
                await asyncio.wait_for(top10_enrichir(), timeout=75)
            except Exception:
                pass
        frais = top10_non_vues()
        random.shuffle(frais)
        questions = [list(q) for q in (frais * (len(meneurs) // max(1, len(frais)) + 1))[:len(meneurs)]]
        partie = Top10Partie(channel, joueurs, exclus, meneurs, temps_phrase, temps_notation, interaction.user.id)
        partie.questions = questions
        T10_PARTIES[channel.id] = partie
        await channel.send(
            f"🔟⚽ **TOP 10 FOOT**\n{' '.join(j.mention for j in joueurs)}\n\n"
            f"À chaque manche : un **thème**, une **question** drôle et une **échelle de 1 à 10**. Chacun reçoit **un nombre différent** et écrit **une phrase** qui y correspond "
            f"(sans écrire le chiffre). Le **meneur** de la manche **note ensuite chaque phrase des autres de 1 à 10** (anonymes).\n"
            f"• Les autres : selon l'écart entre la note du meneur et ton vrai nombre : 🎯 **+10 pts** si c'est exact · **+5** à 1 d'écart · **0** à 2 · **−5** à 3 · **−10** à 4 ou plus.\n"
            f"• Le meneur : **2 × la moyenne** des points que ses notes ont rapportés aux joueurs.\n"
            f"👑 Chaque joueur qui peut être meneur le sera **exactement 2 fois** : **{len(meneurs)} manches** au total.\n"
            f"⏳ {temps_phrase} min pour écrire · {temps_notation} min pour noter.\n"
            f"⏰ Passé le temps, **la manche n'est jamais annulée** : chaque retardataire prend **−{JEU_MALUS_RETARD} pts** (prévenu 1 min avant) et on l'attend.")
        partie.sauver()
        await top10_derouler(partie)
    finally:
        if partie is not None and T10_PARTIES.get(channel.id) is partie:
            T10_PARTIES.pop(channel.id, None)
        parties_en_cours.discard(channel.id)
        parties_taches.pop(channel.id, None)


# ==========================================================
# 5️⃣ TOP 5 À L'AVEUGLE (orgas) — classe 5 joueurs (donnés un par un) selon une stat de foot
# ==========================================================
# Les 5 joueurs d'une manche sont tirés au hasard dans un réservoir vérifié : ils ne sont PAS forcément le top 5 de la stat.
# Stats anciennes / figées uniquement (joueurs retirés, saisons terminées), jamais d'égalité de valeur dans un réservoir.
# Chaque ligne : (nom, valeur affichée à la révélation). Valeur "" = non affichée (sources divergentes de ±1-4 mais l'ordre est unanime).
TOP5_STATS = [
    # "top" = réservoir vérifié (du plus haut au plus bas, valeurs strictement décroissantes, une seule personne par valeur).
    # À chaque manche, 5 entrées sont tirées au hasard dans ce réservoir : elles ne sont pas forcément les 5 premières.
    {"titre": "Meilleurs buteurs de l'histoire de la Bundesliga", "mesure": "buts en Bundesliga",
     "top": [
         ("Gerd Müller", "365"),
         ("Robert Lewandowski", "312"),
         ("Klaus Fischer", "268"),
         ("Jupp Heynckes", "220"),
         ("Manfred Burgsmüller", "213"),
         ("Claudio Pizarro", "197"),
         ("Ulf Kirsten", "181"),
         ("Stefan Kuntz", "179"),
         ("Klaus Allofs", "177"),
         ("Mario Gómez", "170"),
         ("Hannes Löhr", "166"),
         ("Karl-Heinz Rummenigge", "162"),
         ("Bernd Hölzenbein", "160"),
         ("Fritz Walter", "157"),
         ("Marco Reus", "156"),
         ("Thomas Müller", "150"),
         ("Thomas Allofs", "148"),
         ("Stefan Kießling", "144"),
         ("Bernd Nickel", "141"),
         ("Uwe Seeler", "137"),
         ("Horst Hrubesch", "136"),
         ("Giovane Élber", "133"),
         ("Rudi Völler", "132"),
         ("Michael Zorc", "131"),
         ("Karl Allgöwer", "129"),
         ("Dieter Hoeneß", "127"),
         ("Martin Max", "126"),
         ("Georg Volkert", "125"),
         ("Frank Mill", "123"),
         ("Miroslav Klose", "121"),
         ("Roland Wohlfarth", "120"),
         ("Bernd Rupp", "119"),
         ("Pierre Littbarski", "116"),
         ("Lothar Emmerich", "115"),
         ("Reiner Geye", "113"),
         ("Kevin Kurányi", "111"),
         ("Jürgen Klinsmann", "110"),
         ("Jürgen Grabowski", "109"),
         ("Klaus Toppmöller", "108"),
         ("Uwe Rahn", "107"),
         ("Aílton", "106"),
         ("Bruno Labbadia", "103"),
         ("Marco Bode", "101"),
     ]},
    {"titre": "Joueurs avec le plus de matchs de Bundesliga", "mesure": "matchs de Bundesliga",
     "top": [
         ("Charly Körbel", "602"),
         ("Manfred Kaltz", "581"),
         ("Oliver Kahn", "557"),
         ("Klaus Fichtel", "552"),
         ("Miroslav Votava", "546"),
         ("Klaus Fischer", "535"),
         ("Eike Immel", "534"),
         ("Willi Neuberger", ""),
         ("Michael Lameck", "518"),
         ("Uli Stein", "512"),
         ("Thomas Müller", "503"),
         ("Stefan Reuter", "502"),
         ("Bernard Dietz", "495"),
         ("Ditmar Jakobs", "493"),
         ("Claudio Pizarro", "490"),
         ("Reiner Geye", "485"),
         ("Dieter Burdenski", "478"),
         ("Sepp Maier", "473"),
         ("Oliver Reck", "471"),
         ("Christian Wörns", "469"),
         ("Toni Schumacher", "464"),
         ("Michael Zorc", "463"),
         ("Franz-Josef Tenhagen", "457"),
         ("Norbert Nigbur", "456"),
         ("Rolf Rüssmann", "453"),
         ("Stefan Kuntz", "449"),
         ("Manfred Burgsmüller", "447"),
         ("Olaf Thon", "443"),
         ("Mats Hummels", "442"),
         ("Jürgen Grabowski", "441"),
         ("Gerd Zewe", "440"),
         ("Michael Frontzeck", "436"),
         ("Wolfgang Kleff", "433"),
         ("Christian Gentner", "430"),
         ("Andreas Möller", "429"),
         ("Gerd Müller", "427"),
         ("Bernd Nickel", "426"),
         ("Franz Beckenbauer", "424"),
         ("Sigfried Held", "422"),
         ("Gonzalo Castro", "421"),
         ("Horst-Dieter Höttges", "420"),
         ("Heinz Simmet", "419"),
         ("Rudi Bommer", "417"),
         ("Georg Schwarzenbeck", "416"),
         ("Dieter Bast", "412"),
         ("Georg Volkert", "410"),
         ("Wolfgang Overath", "409"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de la Liga", "mesure": "buts en Liga",
     "top": [
         ("Lionel Messi", "474"),
         ("Cristiano Ronaldo", "311"),
         ("Telmo Zarra", ""),
         ("Hugo Sánchez", "234"),
         ("Raúl", "228"),
         ("Alfredo Di Stéfano", "227"),
         ("César Rodríguez", ""),
         ("Quini", "219"),
         ("Pahiño", ""),
         ("Mundo", "195"),
         ("David Villa", "186"),
         ("Guillermo Gorostiza", "183"),
         ("Juan Arza", "182"),
         ("Luis Suárez", "179"),
         ("Samuel Eto'o", "162"),
         ("Luis Aragonés", "160"),
         ("Aritz Aduriz", "158"),
         ("Ferenc Puskás", "156"),
         ("Julio Salinas", "152"),
         ("Adrián Escudero", "150"),
         ("Dani", "147"),
         ("Raúl Tamudo", "146"),
         ("Silvestre Igoa", "140"),
         ("Manuel Badenes", "139"),
         ("László Kubala", "138"),
         ("José Luis Panizo", "136"),
         ("Jesús María Satrústegui", "133"),
         ("Joaquín Murillo", "131"),
         ("Fernando Ansola", "130"),
         ("Lyuboslav Penev", "129"),
         ("Diego Forlán", "128"),
         ("Paco Campos", "127"),
         ("Mario Kempes", "126"),
         ("Epi Fernández", "125"),
         ("Fernando Morientes", "124"),
         ("Emilio Butragueño", "123"),
         ("Herrerita", "119"),
         ("Ronaldo (Brésil)", "117"),
         ("Waldo", "115"),
         ("José Juncosa", "114"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire du Real Madrid", "mesure": "buts (toutes compétitions)",
     "top": [
         ("Cristiano Ronaldo", ""),
         ("Karim Benzema", "354"),
         ("Raúl", "323"),
         ("Alfredo Di Stéfano", "308"),
         ("Santillana", "290"),
     ]},
    {"titre": "Joueurs avec le plus de matchs sous le maillot du Real Madrid", "mesure": "matchs (toutes compétitions)",
     "top": [
         ("Raúl", "741"),
         ("Iker Casillas", "725"),
         ("Manolo Sanchís", "710"),
         ("Sergio Ramos", "671"),
         ("Karim Benzema", "648"),
         ("Santillana", "645"),
         ("Fernando Hierro", ""),
         ("Luka Modrić", "597"),
         ("José Antonio Camacho", "577"),
         ("Pirri", ""),
         ("Marcelo", "546"),
         ("Guti", "542"),
         ("Roberto Carlos", "527"),
     ]},
    {"titre": "Joueurs avec le plus de matchs sous le maillot du FC Barcelone", "mesure": "matchs (toutes compétitions)",
     "top": [
         ("Lionel Messi", "778"),
         ("Xavi", "767"),
         ("Sergio Busquets", "722"),
         ("Andrés Iniesta", "674"),
         ("Gerard Piqué", "616"),
         ("Carles Puyol", "593"),
         ("Migueli", "550"),
         ("Víctor Valdés", "536"),
         ("Jordi Alba", "459"),
         ("Carles Rexach", "449"),
         ("Guillermo Amor", "421"),
         ("Andoni Zubizarreta", "410"),
         ("Dani Alves", "408"),
         ("Joan Segarra", "405"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de la Serie A", "mesure": "buts en Serie A",
     "top": [
         ("Silvio Piola", "274"),
         ("Francesco Totti", "250"),
         ("Gunnar Nordahl", ""),
         ("Giuseppe Meazza", "216"),
         ("Antonio Di Natale", "209"),
         ("Roberto Baggio", "205"),
         ("Kurt Hamrin", "190"),
         ("Alessandro Del Piero", "188"),
         ("Gabriel Batistuta", "183"),
         ("Fabio Quagliarella", ""),
         ("Giampiero Boniperti", "178"),
         ("Amedeo Amadei", "174"),
         ("Giuseppe Savoldi", "168"),
         ("Guglielmo Gabetto", "164"),
         ("Roberto Boninsegna", "162"),
         ("Luca Toni", "157"),
         ("Filippo Inzaghi", "156"),
         ("Luís Vinício", "155"),
         ("István Nyers", "153"),
         ("Adriano Bassetto", "149"),
         ("Omar Sívori", "147"),
         ("Christian Vieri", "142"),
         ("Vincenzo Montella", "141"),
         ("John Hansen", "139"),
         ("Enrico Chiesa", "138"),
         ("Sergio Brighenti", "136"),
         ("Roberto Pruzzo", "133"),
         ("Alessandro Altobelli", "132"),
         ("Felice Borel", "131"),
         ("Ezio Pascutti", "130"),
         ("Roberto Bettega", "129"),
         ("Gianni Rivera", "128"),
         ("Andriy Shevchenko", "127"),
         ("Gonzalo Higuaín", "125"),
         ("Pietro Ferraris", "124"),
         ("David Trezeguet", "123"),
         ("Cristiano Lucarelli", "120"),
     ]},
    {"titre": "Joueurs avec le plus de matchs de Serie A de l'histoire", "mesure": "matchs de Serie A",
     "top": [
         ("Gianluigi Buffon", "657"),
         ("Paolo Maldini", "647"),
         ("Francesco Totti", "619"),
         ("Javier Zanetti", "615"),
         ("Gianluca Pagliuca", "592"),
         ("Dino Zoff", "570"),
         ("Samir Handanović", "566"),
         ("Pietro Vierchowod", "562"),
         ("Fabio Quagliarella", "556"),
         ("Roberto Mancini", "541"),
         ("Silvio Piola", "537"),
         ("Enrico Albertosi", "532"),
         ("Gianni Rivera", "527"),
         ("Giuseppe Bergomi", "519"),
         ("Alberto Gilardino", "514"),
         ("Ciro Ferrara", "500"),
         ("Giovanni Galli", "496"),
         ("Tarcisio Burgnich", "494"),
         ("Andrea Pirlo", "493"),
         ("Giuseppe Favalli", "486"),
         ("Alessandro Del Piero", "478"),
         ("Giacinto Facchetti", "475"),
         ("Franco Baresi", "470"),
         ("Pietro Ferraris", "469"),
         ("Sergio Cervato", "466"),
         ("Franco Causio", "460"),
         ("Daniele De Rossi", "459"),
         ("Alessandro Costacurta", "458"),
         ("Roberto Baggio", "452"),
         ("Dario Dainelli", "446"),
         ("Antonio Di Natale", "445"),
         ("Giampiero Boniperti", "443"),
         ("Mario Corso", "436"),
         ("Giorgio Chiellini", "430"),
         ("Giacomo Mari", "426"),
         ("Franco Janich", "425"),
         ("Amedeo Amadei", "423"),
         ("Luca Marchegiani", "422"),
         ("Fabio Cannavaro", "421"),
         ("Morgan De Sanctis", "419"),
         ("Alessandro Nesta", "417"),
         ("Francesco Antonioli", "416"),
         ("Cesare Maldini", "412"),
         ("Massimo Gobbi", "411"),
         ("Marek Hamšík", "409"),
         ("Sergio Santarini", "406"),
         ("Giorgio Ferrini", "405"),
         ("Mauro Tassotti", "404"),
         ("Sandro Salvadore", "403"),
     ]},
    {"titre": "Joueurs avec le plus de matchs sous le maillot de l'Inter", "mesure": "matchs (toutes compétitions)",
     "top": [
         ("Javier Zanetti", "858"),
         ("Giuseppe Bergomi", "756"),
         ("Giacinto Facchetti", "634"),
         ("Sandro Mazzola", "565"),
         ("Giuseppe Baresi", "559"),
     ]},
    {"titre": "Joueurs avec le plus de matchs sous le maillot du Milan AC", "mesure": "matchs (toutes compétitions)",
     "top": [
         ("Paolo Maldini", "902"),
         ("Franco Baresi", "719"),
         ("Alessandro Costacurta", "663"),
         ("Gianni Rivera", "658"),
         ("Mauro Tassotti", "583"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de la Juventus", "mesure": "buts (toutes compétitions)",
     "top": [
         ("Alessandro Del Piero", "290"),
         ("Giampiero Boniperti", "182"),
         ("Roberto Bettega", "179"),
         ("David Trezeguet", "171"),
         ("Omar Sívori", "165"),
         ("Felice Borel", "163"),
         ("Pietro Anastasi", "132"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de la Ligue 1 (Division 1)", "mesure": "buts en première division française",
     "top": [
         ("Delio Onnis", "299"),
         ("Bernard Lacombe", "255"),
         ("Hervé Revelli", "216"),
         ("Roger Courtois", "210"),
         ("Thadée Cisowski", "206"),
         ("Roger Piantoni", "203"),
     ]},
    {"titre": "Joueurs avec le plus de matchs de Ligue 1 (Division 1)", "mesure": "matchs de Ligue 1",
     "top": [
         ("Mickaël Landreau", ""),
         ("Jean-Luc Ettori", "602"),
         ("Jean-Luc Dropsy", ""),
         ("Dominique Baratelli", "593"),
         ("Alain Giresse", "587"),
         ("Sylvain Kastendeuch", "577"),
         ("Gérard Bertrand-Demanes", "531"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire du PSG", "mesure": "buts (toutes compétitions)",
     "top": [
         ("Kylian Mbappé", "256"),
         ("Edinson Cavani", "200"),
         ("Zlatan Ibrahimović", "156"),
         ("Neymar", "118"),
         ("Pauleta", "109"),
     ]},
    {"titre": "Joueurs avec le plus de matchs sous le maillot de Manchester United", "mesure": "matchs (toutes compétitions)",
     "top": [
         ("Ryan Giggs", "963"),
         ("Bobby Charlton", "758"),
         ("Paul Scholes", "718"),
         ("Bill Foulkes", "688"),
         ("Gary Neville", "602"),
         ("Wayne Rooney", "559"),
         ("David de Gea", "544"),
         ("Alex Stepney", "539"),
         ("Tony Dunne", "535"),
         ("Denis Irwin", "529"),
         ("Joe Spence", "510"),
         ("Arthur Albiston", "485"),
         ("Roy Keane", "480"),
         ("Brian McClair", "471"),
         ("George Best", "470"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de Manchester United", "mesure": "buts (toutes compétitions)",
     "top": [
         ("Wayne Rooney", "253"),
         ("Bobby Charlton", "249"),
         ("Denis Law", "237"),
         ("Jack Rowley", "211"),
         ("George Best", "179"),
         ("Ryan Giggs", "168"),
         ("Mark Hughes", "163"),
         ("Paul Scholes", "155"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de Manchester City", "mesure": "buts (toutes compétitions)",
     "top": [
         ("Sergio Agüero", "260"),
         ("Eric Brook", ""),
         ("Tommy Johnson", "166"),
         ("Colin Bell", "153"),
         ("Joe Hayes", "152"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de Liverpool", "mesure": "buts (toutes compétitions)",
     "top": [
         ("Ian Rush", "346"),
         ("Roger Hunt", "285"),
         ("Gordon Hodgson", "241"),
         ("Billy Liddell", "228"),
         ("Steven Gerrard", "186"),
         ("Robbie Fowler", "183"),
         ("Kenny Dalglish", "172"),
         ("Michael Owen", "158"),
         ("Harry Chambers", "151"),
     ]},
    {"titre": "Joueurs avec le plus de matchs sous le maillot de Liverpool", "mesure": "matchs (toutes compétitions)",
     "top": [
         ("Ian Callaghan", "857"),
         ("Jamie Carragher", "737"),
         ("Steven Gerrard", "710"),
         ("Billy Liddell", "534"),
         ("Kenny Dalglish", "515"),
         ("Ronnie Whelan", "493"),
         ("Phil Thompson", "477"),
         ("Steve Heighway", "475"),
         ("Elisha Scott", "468"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire d'Arsenal", "mesure": "buts (toutes compétitions)",
     "top": [
         ("Thierry Henry", "228"),
         ("Ian Wright", "185"),
         ("Cliff Bastin", "178"),
         ("John Radford", "149"),
         ("Jimmy Lishman", "137"),
         ("Robin van Persie", "132"),
         ("Joe Hulme", "125"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de Chelsea", "mesure": "buts (toutes compétitions)",
     "top": [
         ("Frank Lampard", "211"),
         ("Bobby Tambling", "202"),
         ("Kerry Dixon", "193"),
         ("Didier Drogba", "164"),
         ("Peter Osgood", "150"),
         ("Jimmy Greaves", "132"),
     ]},
    {"titre": "Joueurs avec le plus de matchs sous le maillot de Chelsea", "mesure": "matchs (toutes compétitions)",
     "top": [
         ("Ron Harris", "795"),
         ("Peter Bonetti", "729"),
         ("John Terry", "717"),
         ("Frank Lampard", "648"),
         ("John Hollins", "592"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de Tottenham", "mesure": "buts (toutes compétitions)",
     "top": [
         ("Harry Kane", "280"),
         ("Jimmy Greaves", "266"),
         ("Bobby Smith", "208"),
         ("Martin Chivers", "174"),
         ("Alan Gilzean", "133"),
     ]},
    {"titre": "Joueurs avec le plus de matchs sous le maillot de Tottenham", "mesure": "matchs (toutes compétitions)",
     "top": [
         ("Steve Perryman", ""),
         ("Gary Mabbutt", "611"),
         ("Pat Jennings", "590"),
         ("Cyril Knowles", "506"),
         ("Glenn Hoddle", "490"),
     ]},
    {"titre": "Joueurs avec le plus de matchs de Premier League", "mesure": "matchs de Premier League",
     "top": [
         ("Gareth Barry", "653"),
         ("Ryan Giggs", "632"),
         ("Frank Lampard", "609"),
         ("David James", "572"),
         ("Gary Speed", "535"),
         ("Emile Heskey", "516"),
         ("Mark Schwarzer", "514"),
         ("Jamie Carragher", "508"),
         ("Phil Neville", "505"),
         ("Steven Gerrard", "504"),
         ("Sol Campbell", "503"),
         ("Paul Scholes", "499"),
         ("Jermain Defoe", "496"),
         ("John Terry", "492"),
         ("Wayne Rooney", "491"),
         ("Michael Carrick", "481"),
         ("Sylvain Distin", "469"),
         ("Peter Crouch", "468"),
         ("Aaron Hughes", "455"),
         ("Shay Given", "451"),
         ("Brad Friedel", "450"),
         ("John O'Shea", "445"),
         ("Kevin Davies", "444"),
         ("Petr Čech", "443"),
         ("Alan Shearer", "441"),
         ("Jussi Jääskeläinen", "436"),
         ("Richard Dunne", "431"),
         ("Gareth Southgate", "426"),
         ("Leighton Baines", "420"),
         ("Teddy Sheringham", "418"),
         ("Danny Murphy", "417"),
         ("Andy Cole", "414"),
         ("Nicky Butt", "411"),
         ("Stewart Downing", "408"),
         ("Kevin Nolan", "401"),
         ("Gary Neville", "400"),
         ("Tim Howard", "399"),
         ("Lee Bowyer", "397"),
         ("Damien Duff", "392"),
         ("Aaron Lennon", "388"),
         ("Ashley Cole", "385"),
         ("George Boateng", "384"),
         ("Robbie Fowler", "379"),
         ("Joe Cole", "378"),
         ("Stephen Carr", "377"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de la Premier League", "mesure": "buts en Premier League",
     "top": [
         ("Alan Shearer", "260"),
         ("Harry Kane", "213"),
         ("Wayne Rooney", "208"),
         ("Andy Cole", "187"),
         ("Sergio Agüero", "184"),
         ("Frank Lampard", "177"),
         ("Thierry Henry", "175"),
         ("Robbie Fowler", "163"),
         ("Jermain Defoe", "162"),
         ("Michael Owen", "150"),
         ("Les Ferdinand", "149"),
         ("Teddy Sheringham", "146"),
         ("Robin van Persie", "144"),
         ("Jimmy Floyd Hasselbaink", "127"),
         ("Robbie Keane", "126"),
         ("Nicolas Anelka", "125"),
         ("Dwight Yorke", "123"),
         ("Steven Gerrard", "120"),
         ("Ian Wright", "113"),
         ("Sadio Mané", "111"),
         ("Emile Heskey", "110"),
         ("Ryan Giggs", "109"),
         ("Peter Crouch", "108"),
         ("Paul Scholes", "107"),
         ("Darren Bent", "106"),
         ("Didier Drogba", "104"),
         ("Cristiano Ronaldo", "103"),
         ("Matt Le Tissier", "100"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de la Ligue des champions (qui ne jouent plus en C1)", "mesure": "buts en Ligue des champions",
     "top": [
         ("Cristiano Ronaldo", "140"),
         ("Lionel Messi", "129"),
         ("Karim Benzema", "90"),
         ("Raúl", "71"),
         ("Thomas Müller", "57"),
         ("Ruud van Nistelrooy", "56"),
         ("Thierry Henry", "50"),
         ("Alfredo Di Stéfano", "49"),
         ("Andriy Shevchenko", "48"),
         ("Filippo Inzaghi", "46"),
         ("Didier Drogba", "44"),
         ("Neymar", "43"),
         ("Alessandro Del Piero", "42"),
         ("Sergio Agüero", "41"),
         ("Ferenc Puskás", "36"),
         ("Edinson Cavani", "35"),
         ("Gerd Müller", "34"),
         ("Fernando Morientes", "33"),
         ("Arjen Robben", "31"),
         ("Wayne Rooney", "30"),
         ("David Trezeguet", "29"),
         ("Jean-Pierre Papin", "28"),
         ("Sadio Mané", "27"),
         ("Mario Gómez", "26"),
         ("Mário Jardel", "25"),
     ]},
    {"titre": "Joueurs avec le plus de matchs de Ligue des champions (qui n'y jouent plus)", "mesure": "matchs de Ligue des champions",
     "top": [
         ("Cristiano Ronaldo", "183"),
         ("Iker Casillas", "177"),
         ("Lionel Messi", "163"),
         ("Xavi", "151"),
         ("Raúl", "142"),
         ("Andrés Iniesta", "130"),
         ("Sergio Busquets", "129"),
         ("Gerard Piqué", "124"),
         ("Carles Puyol", "115"),
         ("Gianluigi Buffon", "113"),
         ("Paolo Maldini", "109"),
     ]},
    {"titre": "Joueurs les plus sélectionnés de l'histoire (internationaux retirés)", "mesure": "sélections",
     "top": [
         ("Ahmed Hassan", "184"),
         ("Sergio Ramos", "180"),
         ("Claudio Suárez", "178"),
         ("Hossam Hassan", "177"),
         ("Gianluigi Buffon", "176"),
         ("Mohamed Al-Deayea", "173"),
         ("Iván Hurtado", "168"),
         ("Iker Casillas", "167"),
         ("Cobi Jones", "164"),
         ("Diego Godín", "161"),
         ("Essam El-Hadary", "159"),
         ("Jan Vertonghen", "157"),
         ("Landon Donovan", "155"),
         ("Lothar Matthäus", "150"),
         ("Rafael Márquez", "148"),
         ("Javier Mascherano", "147"),
         ("Robbie Keane", "146"),
         ("Hugo Lloris", "145"),
     ]},
    {"titre": "Joueurs les plus sélectionnés de l'histoire de l'équipe d'Espagne", "mesure": "sélections",
     "top": [
         ("Sergio Ramos", "180"),
         ("Iker Casillas", "167"),
         ("Sergio Busquets", "143"),
         ("Xavi", "133"),
         ("Andrés Iniesta", "131"),
         ("Andoni Zubizarreta", "126"),
         ("Xabi Alonso", "114"),
         ("Carles Puyol", "100"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de l'équipe d'Espagne", "mesure": "buts en sélection",
     "top": [
         ("David Villa", "59"),
         ("Raúl", "44"),
         ("Fernando Torres", "38"),
         ("David Silva", "35"),
         ("Fernando Hierro", "29"),
         ("Fernando Morientes", "27"),
         ("Emilio Butragueño", "26"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de l'équipe d'Allemagne", "mesure": "buts en sélection",
     "top": [
         ("Miroslav Klose", "71"),
         ("Gerd Müller", "68"),
         ("Lukas Podolski", ""),
         ("Karl-Heinz Rummenigge", "45"),
         ("Uwe Seeler", "43"),
         ("Michael Ballack", "42"),
         ("Oliver Bierhoff", "37"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de l'équipe de France (joueurs qui ne jouent plus en Bleu)", "mesure": "buts en sélection",
     "top": [
         ("Olivier Giroud", ""),
         ("Thierry Henry", "51"),
         ("Michel Platini", "41"),
         ("Karim Benzema", "37"),
         ("David Trezeguet", "34"),
         ("Zinédine Zidane", "31"),
         ("Youri Djorkaeff", "28"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de la sélection du Brésil (joueurs retirés)", "mesure": "buts en sélection",
     "top": [
         ("Pelé", "77"),
         ("Ronaldo", "62"),
         ("Romário", ""),
         ("Zico", ""),
         ("Bebeto", ""),
         ("Rivaldo", "35"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire de la Coupe du monde (joueurs retirés)", "mesure": "buts en Coupe du monde",
     "top": [
         ("Miroslav Klose", "16"),
         ("Ronaldo (Brésil)", "15"),
         ("Gerd Müller", "14"),
         ("Just Fontaine", "13"),
         ("Pelé", "12"),
         ("Gabriel Batistuta", "10"),
     ]},
    {"titre": "Plus de buts marqués par un joueur sur une seule Coupe du monde", "mesure": "buts sur le tournoi",
     "top": [
         ("Just Fontaine (1958)", "13"),
         ("Sándor Kocsis (1954)", "11"),
         ("Gerd Müller (1970)", "10"),
         ("Eusébio (1966)", "9"),
         ("Ronaldo (2002)", "8"),
         ("Grzegorz Lato (1974)", "7"),
     ]},
    {"titre": "Saisons de Premier League classées par nombre de points", "mesure": "points sur la saison",
     "top": [
         ("Manchester City 2017-18", "100"),
         ("Liverpool 2019-20", "99"),
         ("Manchester City 2018-19", "98"),
         ("Liverpool 2018-19", "97"),
         ("Chelsea 2004-05", "95"),
     ]},
    {"titre": "Saisons de Bundesliga classées par nombre de points", "mesure": "points sur la saison",
     "top": [
         ("Bayern 2012-13", "91"),
         ("Bayern 2013-14", "90"),
         ("Dortmund 2011-12", "81"),
         ("Dortmund 2019-20", "69"),
         ("Dortmund 2012-13", "66"),
     ]},
    {"titre": "Saisons de Liga classées par nombre de points", "mesure": "points sur la saison",
     "top": [
         ("Barcelone 2012-13", "100"),
         ("Barcelone 2009-10", "99"),
         ("Real Madrid 2009-10", "96"),
         ("Real Madrid 2023-24", "95"),
         ("Barcelone 2017-18", "93"),
     ]},
    {"titre": "Saisons de championnat classées par nombre de points (grands championnats)", "mesure": "points sur la saison",
     "top": [
         ("Juventus 2013-14 (Serie A)", "102"),
         ("Manchester City 2017-18 (Premier League)", "100"),
         ("Liverpool 2019-20 (Premier League)", "99"),
         ("Manchester City 2018-19 (Premier League)", "98"),
         ("Inter 2006-07 (Serie A)", "97"),
         ("PSG 2015-16 (Ligue 1)", "96"),
         ("Bayern 2012-13 (Bundesliga)", "91"),
         ("Bayern 2013-14 (Bundesliga)", "90"),
     ]},
    {"titre": "Joueurs avec le plus de matchs de Liga de l'histoire", "mesure": "matchs de Liga",
     "top": [
         ("Andoni Zubizarreta", "622"),
         ("Raúl García", "609"),
         ("Raúl", "550"),
         ("Eusebio", "543"),
         ("Francisco Buyo", "542"),
         ("Sergio Ramos", "536"),
         ("Manolo Sanchís", "523"),
         ("Lionel Messi", "520"),
         ("Iker Casillas", "510"),
         ("Xavi", "505"),
         ("Miquel Soler", "504"),
         ("Fernando Hierro", "497"),
         ("José Mari Bakero", "483"),
         ("Sergio Busquets", "481"),
         ("Joaquín Alonso", "479"),
         ("José Ramón Esnaola", "469"),
         ("José Ángel Iribar", "466"),
         ("Miguel Ángel Nadal", "463"),
         ("Santillana", "461"),
         ("Juan Antonio Larrañaga", "460"),
         ("Manuel Jiménez", "458"),
         ("Jesús María Zamora", "455"),
         ("Cristóbal", "454"),
         ("Aitor Begiristain", "453"),
         ("Joseba Etxeberria", "452"),
         ("Quini", "448"),
         ("Pedro Munitis", "447"),
         ("Ismael Urzaiz", "445"),
         ("Aritz Aduriz", "443"),
         ("Andrés Iniesta", "442"),
         ("Karim Benzema", "439"),
         ("Paco Gento", "437"),
         ("Dani Alves", "436"),
         ("Gallego", "433"),
         ("Patxi Salinas", "432"),
         ("Eloy", "430"),
         ("Rafael Gordillo", "428"),
         ("José María Lumbreras", "423"),
     ]},
    {"titre": "Meilleurs buteurs de l'histoire en sélection nationale (joueurs retirés de la sélection)", "mesure": "buts en sélection",
     "top": [
         ("Ali Daei", "108"),
         ("Sunil Chhetri", "95"),
         ("Mokhtar Dahari", "89"),
         ("Ferenc Puskás", "84"),
         ("Hussein Saeed", "78"),
         ("Pelé", "77"),
         ("Sándor Kocsis", "75"),
         ("Miroslav Klose", "71"),
         ("Piyapong Pue-on", "70"),
         ("Luis Suárez", "69"),
         ("Gerd Müller", "68"),
         ("Didier Drogba", "65"),
         ("Jasem Al-Huwaidi", "63"),
         ("Ronaldo (Brésil)", "62"),
         ("Abdul Ghani Minhat", "61"),
         ("David Villa", "59"),
         ("Edinson Cavani", "58"),
         ("Olivier Giroud", "57"),
         ("Gabriel Batistuta", "56"),
         ("Romário", "55"),
         ("Wayne Rooney", "53"),
         ("Jon Dahl Tomasson", "52"),
     ]},
]
TOP5_POINTS = {0: 10, 2: 7, 3: 5, 4: 3, 5: 0}          # points selon le nombre d'erreurs (1 erreur seule est impossible dans un classement)
TOP5_RANGS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]


def top5_points(nb_erreurs: int) -> int:
    return TOP5_POINTS.get(nb_erreurs, 0)


class Top5Manche:
    def __init__(self, stat, fin, lanceur_id):
        self.stat = stat
        pool = stat["top"]
        indices = sorted(random.sample(range(len(pool)), 5))       # 5 places quelconques du réservoir, ordre conservé
        self.tirage = [pool[i] for i in indices]                   # [(nom, valeur)] du plus haut au plus bas
        self.noms = [n for n, _ in self.tirage]                    # vrai ordre
        self.ordre = self.noms[:]                       # ordre dans lequel les noms sont donnés (le même pour tout le monde)
        random.shuffle(self.ordre)
        self.fin = fin
        self.lanceur_id = lanceur_id
        self.ouvert = True
        self.joueurs = {}                               # uid -> {nom: rang choisi}, rempli au fur et à mesure (choix définitifs)
        self.evt = asyncio.Event()                      # le lanceur / un orga veut révéler tout de suite

    def termine(self, uid) -> bool:
        return len(self.joueurs.get(uid, {})) >= len(self.ordre)

    def erreurs(self, uid) -> int:
        choix = self.joueurs.get(uid, {})
        return sum(1 for i, n in enumerate(self.noms) if choix.get(n) != i + 1)


def top5_texte_perso(manche, uid) -> str:
    choix = manche.joueurs.get(uid, {})
    lignes = [f"5️⃣ **{manche.stat['titre']}**", f"📊 Stat : **{manche.stat['mesure']}**", ""]
    deja = {r: n for n, r in choix.items()}
    for r in range(1, 6):
        lignes.append(f"{TOP5_RANGS[r - 1]} {deja.get(r, '…')}")
    if len(choix) < len(manche.ordre):
        suivant = manche.ordre[len(choix)]
        lignes += ["", f"➡️ Joueur {len(choix) + 1}/5 : **{suivant}**", "À quelle place le mets-tu (n°1 = le plus haut sur la stat) ? **Ton choix est définitif.**"]
    else:
        lignes += ["", "✅ **Classement terminé !** Il est verrouillé : attends la révélation."]
    return "\n".join(lignes)


class Top5PlacerView(View):
    """Vue privée d'un joueur : un nom à la fois, des boutons pour choisir sa place (définitif)."""
    def __init__(self, manche, uid):
        super().__init__(timeout=900)
        self.manche, self.uid = manche, uid
        self.construire()

    def construire(self):
        self.clear_items()
        choix = self.manche.joueurs.setdefault(self.uid, {})
        if len(choix) >= len(self.manche.ordre):
            return
        pris = set(choix.values())
        for r in range(1, 6):
            b = Button(label=f"n°{r}", emoji=TOP5_RANGS[r - 1], style=discord.ButtonStyle.primary, disabled=r in pris, row=0)
            b.callback = self.fabrique(r)
            self.add_item(b)

    def fabrique(self, rang):
        async def callback(interaction: discord.Interaction):
            m, uid = self.manche, self.uid
            if interaction.user.id != uid:
                await interaction.response.send_message("⛔ Ce n'est pas ta feuille.", ephemeral=True)
                return
            if not m.ouvert:
                await interaction.response.edit_message(content="⌛ Le temps est écoulé, la manche est terminée.", view=None)
                return
            choix = m.joueurs.setdefault(uid, {})
            if len(choix) >= len(m.ordre) or rang in choix.values():
                await interaction.response.edit_message(content=top5_texte_perso(m, uid), view=Top5PlacerView(m, uid))
                return
            choix[m.ordre[len(choix)]] = rang
            if len(choix) == len(m.ordre) - 1:                      # il ne reste qu'une place pour le dernier nom : on la lui donne
                restant = ({1, 2, 3, 4, 5} - set(choix.values())).pop()
                choix[m.ordre[len(choix)]] = restant
            await interaction.response.edit_message(content=top5_texte_perso(m, uid), view=Top5PlacerView(m, uid))
        return callback


class Top5JouerView(View):
    """Message public de la manche : chacun clique pour ouvrir sa feuille privée."""
    def __init__(self, manche):
        super().__init__(timeout=None)
        self.manche = manche

    @discord.ui.button(label="Jouer cette manche", emoji="🎮", style=discord.ButtonStyle.success)
    async def bouton_jouer(self, interaction: discord.Interaction, button):
        m = self.manche
        if not m.ouvert:
            await interaction.response.send_message("⌛ Cette manche est terminée.", ephemeral=True)
            return
        uid = interaction.user.id
        await interaction.response.send_message(top5_texte_perso(m, uid), view=Top5PlacerView(m, uid), ephemeral=True)

    @discord.ui.button(label="Révéler maintenant", emoji="⏹️", style=discord.ButtonStyle.secondary)
    async def bouton_reveler(self, interaction: discord.Interaction, button):
        if interaction.user.id != self.manche.lanceur_id and not is_staff(interaction.user):
            await interaction.response.send_message("⛔ Seul celui qui a lancé la partie (ou un orga) peut révéler avant la fin du temps.", ephemeral=True)
            return
        self.manche.evt.set()
        await interaction.response.send_message("⏹️ Révélation demandée.", ephemeral=True)


def top5_embed_resultat(manche, numero, total, gains):
    stat = manche.stat
    vrai = "\n".join(f"{TOP5_RANGS[i]} **{n}**" + (f" — {v} {stat['mesure']}" if v else "") for i, (n, v) in enumerate(manche.tirage))
    lignes = [f"**Le vrai classement :**\n{vrai}\n"]
    if not manche.joueurs:
        lignes.append("⌛ Personne n'a joué cette manche.")
    for uid in sorted(manche.joueurs, key=lambda u: -gains.get(u, 0)):
        choix = manche.joueurs[uid]
        if not manche.termine(uid):
            lignes.append(f"▫️ <@{uid}> n'a pas fini son classement ({len(choix)}/5) → **0 pt**")
            continue
        par_rang = {r: n for n, r in choix.items()}
        detail = " · ".join(f"{TOP5_RANGS[r - 1]}{'✅' if par_rang[r] == manche.noms[r - 1] else '❌'}" for r in range(1, 6))
        lignes.append(f"▫️ <@{uid}> : **{manche.erreurs(uid)} erreur(s)** → **+{gains.get(uid, 0)} pts**\n> {detail}")
        lignes.append("> " + " → ".join(f"{TOP5_RANGS[r - 1]} {par_rang[r]}" for r in range(1, 6)))
    texte = "\n".join(lignes)
    return discord.Embed(title=f"5️⃣ Résultat — manche {numero}/{total}", description=texte[:4000], color=discord.Color.green())


@bot.tree.command(name="top5", description="5️⃣ Top 5 à l'aveugle (organisateurs uniquement)")
@app_commands.default_permissions(manage_messages=True)
@app_commands.guild_only()
@app_commands.describe(
    manches="Nombre de manches (défaut : 3)",
    temps="Secondes par manche (défaut : 120)"
)
async def slash_top5(
    interaction: discord.Interaction,
    manches: app_commands.Range[int, 1, 8] = 3,
    temps: app_commands.Range[int, 30, 600] = 120
):
    # Commande réservée aux orgas : aux autres on ne dévoile rien.
    if not is_staff(interaction.user):
        await interaction.response.send_message("⛔ Tu n'as pas la permission d'utiliser cette commande.", ephemeral=True)
        return
    if not await reserver_salon(interaction):
        return
    channel = interaction.channel
    scores = {}
    stats = random.sample(TOP5_STATS, min(manches, len(TOP5_STATS)))
    try:
        await interaction.response.send_message(
            f"5️⃣ **TOP 5 À L'AVEUGLE** — {len(stats)} manche(s), {temps}s chacune.\n"
            "Je donne une **stat** (ex. « les joueurs avec le plus de matchs à Liverpool »). Je te donne **5 joueurs** qui ne sont **pas forcément le top 5** de cette stat "
            "(ils peuvent être pris n'importe où dans le classement). Tu les reçois **un nom après l'autre**, dans un ordre mélangé, "
            "et tu dois les classer de **n°1 (le plus haut sur la stat) à n°5 (le plus bas)** **sans pouvoir revenir en arrière** : ton choix est **définitif** !\n"
            "🎮 Clique sur **Jouer cette manche** : ta feuille s'ouvre **en privé** (tout le monde joue en même temps, dans le même ordre).\n"
            "🏆 **Tout bon : 10 pts** · 2 erreurs : **7 pts** · 3 erreurs : **5 pts** · 4 erreurs : **3 pts** · 5 erreurs : **0 pt**. "
            "Pas fini à temps = 0 pt. Le lanceur (ou un orga) peut révéler plus tôt avec le bouton ⏹️.")
        for numero, stat in enumerate(stats, start=1):
            manche = Top5Manche(stat, time.time() + temps, interaction.user.id)
            vue = Top5JouerView(manche)
            msg = await channel.send(embed=discord.Embed(
                title=f"5️⃣ Manche {numero}/{len(stats)}",
                description=(f"**{stat['titre']}**\n📊 Stat : **{stat['mesure']}**\n\n"
                             f"Tu vas recevoir **5 joueurs, un par un** (pas forcément le top 5 de la stat !) : classe-les du **n°1** (le plus haut sur cette stat) au **n°5** (le plus bas).\n"
                             f"⏳ **{temps} secondes**"),
                color=discord.Color.blue()), view=vue)
            try:
                await asyncio.wait_for(manche.evt.wait(), timeout=temps)
            except asyncio.TimeoutError:
                pass
            manche.ouvert = False
            try:
                await msg.edit(view=None)
            except discord.HTTPException:
                pass
            gains = {}
            for uid in manche.joueurs:
                gains[uid] = top5_points(manche.erreurs(uid)) if manche.termine(uid) else 0
                scores[uid] = scores.get(uid, 0) + gains[uid]
            await channel.send(embed=top5_embed_resultat(manche, numero, len(stats), gains))
            if numero < len(stats):
                suivant = ChiffresSuivantView(interaction.user.id)
                msg_suivant = await channel.send("➡️ Quand tout le monde a vu le classement, clique pour lancer la manche suivante.", view=suivant)
                try:
                    await asyncio.wait_for(suivant.event.wait(), timeout=300)
                except asyncio.TimeoutError:
                    try:
                        await msg_suivant.edit(view=None)
                    except discord.HTTPException:
                        pass
        await channel.send(embed=discord.Embed(title="🏆 Classement final — Top 5 à l'aveugle", description=format_scores(scores), color=discord.Color.gold()))
    finally:
        parties_en_cours.discard(channel.id)
        parties_taches.pop(channel.id, None)


# ==========================================
# 🕵️ DEVINE LE JOUEUR — la carrière d'un joueur racontée de travers, 4 indices
# ==========================================
DEVINE_POINTS = [5, 3, 2, 1]          # points si on trouve à l'indice 1, 2, 3, 4
DEVINE_AMBIGUS = {"ronaldo", "sergio"}  # noms trop vagues : on demande de préciser (la réponse n'est pas validée)

DEVINE_JOUEURS = [
    {"nom": "Thierry Henry", "alias": ["henry", "titi"],
     "indices": [
         "Un garçon très doué se fait recruter par un vieux monsieur, puis envoyé ailleurs, où il ne sait pas quoi faire pendant des mois.",
         "Le même vieux monsieur le rappelle et lui dit de changer de place. Dès lors, tout le monde l'adore.",
         "Il devient le meilleur de l'histoire de sa boîte, puis la quitte pour tout gagner en une seule année.",
         "Il finit sa carrière très loin de chez lui, et tout un pays lui en veut encore pour un geste du bras.",
     ]},
    {"nom": "Andrea Pirlo", "alias": ["pirlo"],
     "indices": [
         "Un monsieur calme ne court jamais, mais on lui donne le ballon dès qu'il y a un problème.",
         "Son club l'envoie en prêt à droite à gauche. Un entraîneur lui dit de reculer d'un cran et il devient bien meilleur.",
         "Son club le laisse partir gratuitement parce qu'il est trop vieux, et le rival en profite pendant des années.",
         "Un jour, il tire un penalty d'une façon que personne n'ose faire, puis il finit sa carrière loin de chez lui.",
     ]},
    {"nom": "Gareth Bale", "alias": ["bale"],
     "indices": [
         "Un monsieur arrive dans un club et ne gagne aucun match pendant des mois et des mois. Personne ne comprend ce qu'il fait là.",
         "On lui demande de changer de rôle, il devient très rapide, et on le paie plus cher que n'importe qui avant lui pour le faire déménager.",
         "Il passe des années au même endroit et gagne plus de trophées que presque tout le monde, mais l'entraîneur finit par ne plus le faire jouer.",
         "Il marque un jour un but acrobatique avec le dos tourné, puis il dit que son vrai sport préféré se joue avec un petit trou.",
     ]},
    {"nom": "Olivier Giroud", "alias": ["giroud"],
     "indices": [
         "Un monsieur doit prouver à chaque fois qu'il n'est pas le premier choix, et il le prouve à chaque fois sans que personne le remarque.",
         "Il commence dans de petits clubs, devient champion avec un club qui n'avait jamais rien gagné, puis traverse la mer.",
         "Il passe plusieurs années dans un club, puis va chez le rival de la même ville, avant de changer encore d'endroit.",
         "Il bat un record de sa sélection qui appartenait à quelqu'un de bien plus célèbre que lui.",
     ]},
    {"nom": "Zlatan Ibrahimović", "alias": ["ibrahimovic", "ibra", "zlatan"],
     "indices": [
         "Un monsieur très sûr de lui change de maison tous les deux ans, et à chaque fois il explique que c'est grâce à lui que ça marche.",
         "Il commence dans son petit pays, puis il enchaîne les trophées partout où il va. Il a joué pour les deux équipes qui se détestent dans une même ville.",
         "À un âge où les autres arrêtent, il se déchire le genou, mais il continue de jouer des années, très loin de chez lui.",
         "On lui a fait une statue devant le stade de son tout premier club, et il l'a probablement trouvée trop petite.",
     ]},
    {"nom": "Ronaldinho", "alias": ["ronaldinho", "ronaldinho gaucho"],
     "indices": [
         "Un monsieur sourit tout le temps sur le terrain et n'a pas l'air de s'entraîner beaucoup.",
         "Il quitte son pays pour un club moyen, puis il va dans un grand club où même les supporters adverses se lèvent pour l'applaudir.",
         "Il perd peu à peu sa place et part finir sa carrière dans des clubs de moins en moins connus, dans plusieurs pays.",
         "Un jour, il envoie le ballon de très loin au-dessus d'un gardien qui n'a rien compris.",
     ]},
    {"nom": "Karim Benzema", "alias": ["benzema", "karim"],
     "indices": [
         "Un monsieur fait presque tout le travail à la place de son voisin pendant des années, sans que personne le remercie.",
         "Il part très jeune de chez lui et reste très longtemps dans l'ombre d'un collègue plus médiatique.",
         "Quand le collègue s'en va, il devient enfin le patron et reçoit la récompense individuelle ultime.",
         "Il est écarté de l'équipe nationale pendant des années à cause d'une histoire de chantage, puis il finit sa carrière là où il y a beaucoup de sable.",
     ]},
    {"nom": "Kevin De Bruyne", "alias": ["de bruyne", "debruyne", "kdb", "bruyne"],
     "indices": [
         "Un monsieur est jugé pas assez bon par un entraîneur, et il prouve ensuite à tout le monde que cet entraîneur avait tort.",
         "Il est prêté, puis revendu, puis il devient le meilleur de son poste dans un pays qui n'est pas le sien.",
         "Il passe très longtemps à servir sur un plateau les buts de ses coéquipiers, jusqu'à ce qu'on lui dise qu'on n'a plus besoin de lui.",
         "Il finit sa carrière là où on mange beaucoup de pizzas.",
     ]},
    {"nom": "Neymar", "alias": ["neymar", "neymar jr"],
     "indices": [
         "Un garçon est tellement fort que tout le monde le compare à son idole, mais on le critique tout le temps parce qu'il tombe beaucoup.",
         "Il quitte son club d'enfance pour jouer avec son meilleur ami, puis il veut sortir de son ombre.",
         "Il part pour un montant jamais vu avant, qui n'a toujours pas été battu, et il n'est jamais à 100 % à cause des blessures.",
         "Il bat le record d'un très ancien roi de son pays, puis il retourne dans son club d'enfance après un détour chaud et sec.",
     ]},
    {"nom": "Kylian Mbappé", "alias": ["mbappe", "kylian"],
     "indices": [
         "Un adolescent est déjà plus connu que son entraîneur.",
         "Il est d'abord prêté, puis acheté pour un montant énorme.",
         "Il reste longtemps dans le même club, il en devient le meilleur buteur, et pendant des années tout le monde dit qu'il va partir sans que ça arrive.",
         "Il marque trois fois dans un match très important et perd quand même. Puis il finit par rejoindre le club dont il rêvait depuis tout petit.",
     ]},
    {"nom": "Robert Lewandowski", "alias": ["lewandowski", "lewa", "lewy"],
     "indices": [
         "Un garçon est renvoyé de son club formateur à cause de son physique, puis il revient plus fort que tout le monde.",
         "Il devient champion dans un pays, puis dans un autre, sans jamais changer de rôle : marquer.",
         "Il bat un record de buts qui tenait depuis une éternité.",
         "Il quitte un club tout rouge pour un club bleu et rouge, alors qu'il n'avait presque plus rien à y prouver.",
     ]},
    {"nom": "Luka Modrić", "alias": ["modric"],
     "indices": [
         "Un petit gabarit est prêté deux fois à des petits clubs avant d'être jugé assez bon pour son club.",
         "Il part à l'étranger, où il galère pendant un an, puis il devient indispensable.",
         "À un âge avancé, il reçoit la récompense individuelle suprême, alors qu'elle était réservée à deux autres depuis très longtemps.",
         "Il perd une finale avec son pays, mais on lui donne quand même un trophée personnel à la fin.",
     ]},
    {"nom": "Lionel Messi", "alias": ["messi", "leo messi", "lionel", "la pulga"],
     "indices": [
         "Un tout petit garçon doit se faire piquer régulièrement pour grandir, et il finit par être énorme dans son domaine.",
         "Il signe son premier contrat sur un bout de papier, puis reste très longtemps dans la même boîte avant de s'en faire virer pour un problème de comptabilité.",
         "Il change de pays, ne gagne presque rien d'important, puis part se mettre au soleil.",
         "Il gagne enfin le seul trophée qui lui manquait, et tout un pays pleure de joie.",
     ]},
    {"nom": "Cristiano Ronaldo", "alias": ["cristiano ronaldo", "cristiano", "cr7", "c ronaldo"],
     "indices": [
         "Un gamin d'une île sait déjà qu'il sera le meilleur du monde, et il passe sa vie à compter ses abdos.",
         "Il part très jeune de chez lui, un vieil entraîneur lui fait confiance, et il gagne rapidement une grosse récompense individuelle.",
         "Il change de pays plusieurs fois, retourne même au premier endroit où on l'a aimé, et gagne partout où il passe.",
         "Il finit sa carrière loin de l'Europe, et il crie toujours le même mot après chaque but.",
     ]},
    {"nom": "Zinédine Zidane", "alias": ["zidane", "zizou", "zinedine"],
     "indices": [
         "Un monsieur qui commence à perdre ses cheveux danse avec un ballon sans jamais courir vite.",
         "Il grandit dans le sud, change de ville plusieurs fois, jusqu'à ce qu'un très gros club le prenne pour un montant jamais vu avant.",
         "Il marque une volée magnifique lors d'un match très important, puis devient entraîneur et gagne tout trois fois de suite.",
         "Il termine sa carrière par un geste de la tête qu'on lui reproche encore.",
     ]},
    {"nom": "Antoine Griezmann", "alias": ["griezmann", "grizou", "antoine"],
     "indices": [
         "Un petit garçon est refusé partout parce qu'il est trop petit, et il part loin de chez lui pour avoir sa chance.",
         "Il passe d'un petit club à un plus gros, puis part pour un club encore plus gros où ça se passe mal, avant de revenir à son ancien club.",
         "Il annonce son choix dans un documentaire télévisé qui énerve beaucoup de monde.",
         "Il fait une danse de jeu vidéo pour fêter ses buts avec son pays.",
     ]},
    {"nom": "Paul Pogba", "alias": ["pogba", "paul"],
     "indices": [
         "Un jeune garçon se dispute avec son club formateur et part gratuitement, puis devient excellent ailleurs.",
         "Il revient à la maison pour un montant record, mais ne retrouve jamais son meilleur niveau.",
         "Il repart gratuitement, retourne dans le club où il était excellent, mais enchaîne les blessures et les suspensions.",
         "Il fait des danses bizarres avec ses mains et lève un trophée avec son pays.",
     ]},
    {"nom": "N'Golo Kanté", "alias": ["kante", "ngolo", "ngolo kante"],
     "indices": [
         "Un monsieur très discret court partout sur le terrain, sourit tout le temps, et personne n'a jamais vraiment entendu le son de sa voix.",
         "Il aide un petit club à gagner ce que personne ne pensait possible, puis un gros club le prend.",
         "Il gagne beaucoup de trophées, puis quitte l'Europe pour aller gagner plus d'argent.",
         "Un proverbe dit que la planète est recouverte d'eau à 70 % et que le reste, c'est lui.",
     ]},
    {"nom": "Mohamed Salah", "alias": ["salah", "mo salah"],
     "indices": [
         "Un garçon fait plusieurs heures de route chaque jour pour pouvoir jouer au football.",
         "Il est jugé pas assez bon par un gros club, est prêté à plusieurs endroits, puis est racheté par un autre gros club.",
         "Il bat le record de buts en une saison dans un championnat très difficile.",
         "Dans son pays, on l'appelle comme un roi des temps anciens.",
     ]},
    {"nom": "Sergio Ramos", "alias": ["ramos"],
     "indices": [
         "Un monsieur très agressif marque souvent de la tête et passe son temps à se faire exclure.",
         "Il quitte son premier club très jeune pour un plus gros, et y reste des années et des années.",
         "Il marque de la tête dans les dernières minutes d'un match où son équipe perd presque, et sauve tout.",
         "Il quitte son club de toujours pour aller dans la ville des lumières.",
     ]},
    {"nom": "Wayne Rooney", "alias": ["rooney", "wayne"],
     "indices": [
         "Un garçon marque à 16 ans un but magnifique qui arrête une très longue série de victoires d'un autre club.",
         "Il part pour un gros club où il reste longtemps et gagne tout ce qu'il y a à gagner.",
         "Il devient le meilleur buteur de l'histoire de son club.",
         "Il revient dans son tout premier club avant de partir finir loin de chez lui.",
     ]},
    {"nom": "Steven Gerrard", "alias": ["gerrard", "stevie g"],
     "indices": [
         "Un monsieur passe toute sa vie dans le même club en rêvant d'un titre précis qu'il ne gagne jamais.",
         "Il mène son équipe à une remontée improbable après avoir été mené largement à la mi-temps d'un match très important.",
         "Il rate pourtant le titre de ses rêves à cause d'une glissade.",
         "Il termine sa carrière loin de chez lui, puis devient entraîneur dans le pays du whisky.",
     ]},
    {"nom": "Ronaldo Nazário", "alias": ["ronaldo nazario", "nazario", "r9", "le phenomene", "ronaldo luis nazario"],
     "indices": [
         "Un jeune garçon est tellement rapide et puissant qu'on dit qu'il n'est pas humain.",
         "Il traverse l'océan, puis l'Europe, change de club presque chaque année au début et inscrit des buts à la pelle.",
         "Il se blesse gravement aux genoux plusieurs fois, et tout le monde pense qu'il ne reviendra jamais.",
         "Il revient et gagne un grand tournoi avec son pays, avec une coupe de cheveux très étrange.",
     ]},
    {"nom": "Andrés Iniesta", "alias": ["iniesta"],
     "indices": [
         "Un petit garçon pleure en quittant sa famille pour aller dans un centre de formation, puis devient un maître à jouer silencieux.",
         "Il passe presque toute sa carrière au même endroit avec ses amis d'enfance, et ils gagnent tout ensemble.",
         "Il marque un but à la fin d'un match très important qui rend tout un pays heureux pour la première fois.",
         "Il finit sa carrière à l'autre bout du monde, dans un pays qu'on n'imaginait pas pour un joueur de ce niveau.",
     ]},
    {"nom": "Sergio Agüero", "alias": ["aguero", "kun aguero", "kun"],
     "indices": [
         "Un adolescent joue en première division à 15 ans, plus jeune que presque tout le monde avant lui.",
         "Il devient le meilleur de ses collègues, puis change de pays pour un autre grand club.",
         "Il marque à la dernière seconde du dernier match, et son club gagne enfin après une très longue attente.",
         "Il arrête sa carrière brutalement à cause d'un problème au cœur, puis devient une star de la diffusion en direct sur internet.",
     ]},
    {"nom": "Luis Suárez", "alias": ["suarez", "luis suarez"],
     "indices": [
         "Un monsieur est très bon pour marquer, mais encore meilleur pour avoir des problèmes avec les règles.",
         "Il mord un adversaire plusieurs fois, dans plusieurs clubs.",
         "Il gagne tout avec un club où il retrouve son ami et un très petit génie, puis se fait virer par un coup de téléphone.",
         "Il termine sa carrière en jouant au soleil avec son meilleur ami.",
     ]},
    {"nom": "Eden Hazard", "alias": ["hazard", "eden"],
     "indices": [
         "Un garçon est tellement fort que tout le monde dit qu'il peut devenir le meilleur du monde, mais il s'entraîne peu et prend du poids pendant les vacances.",
         "Il part d'un petit pays vers un autre, gagne beaucoup avec un club bleu, puis part pour le club de ses rêves.",
         "Une fois dans le club de ses rêves, il se blesse tout le temps et n'est plus jamais le même.",
         "Il arrête sa carrière bien plus tôt que prévu, en disant qu'il a tout donné.",
     ]},
    {"nom": "Manuel Neuer", "alias": ["neuer"],
     "indices": [
         "Un monsieur joue avec ses pieds comme un attaquant et laisse tout le monde bouche bée alors qu'on lui demande juste de garder les cages.",
         "Il passe de son club d'enfance au plus grand club de son pays, ce qui énerve tous les fans de son club d'origine.",
         "Il gagne tout avec ce club, plusieurs fois, et avec son pays.",
         "Il sort tellement loin de ses cages qu'on dit qu'il joue en défense.",
     ]},
    {"nom": "Didier Drogba", "alias": ["drogba"],
     "indices": [
         "Un monsieur ne devient professionnel qu'à presque 23 ans, et pourtant il devient une légende.",
         "Il devient connu dans un club du sud d'un pays, puis part dans un autre pays pour une somme énorme.",
         "Il marque de la tête en toute fin de match, puis réussit le dernier penalty de la séance qui donne la plus grosse récompense à son club.",
         "Il utilise un micro à la télévision pour demander à tout son pays d'arrêter les combats.",
     ]},
    {"nom": "Ángel Di María", "alias": ["di maria", "dimaria", "fideo"],
     "indices": [
         "Un monsieur est souvent sous-estimé, mais il fait toujours quelque chose quand il y a un gros match.",
         "Il part en Europe, change de club plusieurs fois et gagne beaucoup partout, malgré un passage raté dans un club anglais.",
         "Il marque dans plusieurs finales avec son pays, qui n'avait rien gagné pendant des décennies.",
         "Il revient à la fin de sa carrière dans le club de ses débuts, dans la ville où il est né.",
     ]},
]


def devine_nettoyer(texte: str) -> str:
    t = normaliser(texte)
    t = re.sub(r"[^a-z0-9 ]", " ", t.replace("'", ""))
    return re.sub(r"\s+", " ", t).strip()


def devine_est_bon(joueur: dict, reponse: str) -> bool:
    """Vrai si la réponse correspond au joueur (nom complet, nom de famille ou surnom, fautes légères tolérées)."""
    rep = devine_nettoyer(reponse)
    if not rep:
        return False
    candidats = {devine_nettoyer(joueur["nom"])} | {devine_nettoyer(a) for a in joueur["alias"]}
    if rep in candidats:
        return True
    return any(len(c) >= 5 and difflib.SequenceMatcher(None, rep, c).ratio() >= 0.86 for c in candidats)


class DevineManche:
    def __init__(self, joueur: dict, joueurs: set):
        self.joueur = joueur
        self.joueurs = set(joueurs)
        self.trouve = {}          # uid -> index de l'indice où il a trouvé (0 à 3)
        self.etat = {}            # uid -> "rep" / "passer" pour l'indice en cours
        self.indice = 0
        self.ouvert = False
        self.evt = asyncio.Event()

    def nouvel_indice(self, i: int):
        self.indice = i
        self.etat = {}
        self.evt = asyncio.Event()
        self.ouvert = True

    def verifier_fin(self):
        if all(u in self.trouve or u in self.etat for u in self.joueurs):
            self.evt.set()


class DevineModal(discord.ui.Modal):
    def __init__(self, manche: DevineManche):
        super().__init__(title="Ta réponse (définitive)")
        self.manche = manche
        self.indice_ouvert = manche.indice
        self.champ = discord.ui.TextInput(label="Quel est ce joueur ?", max_length=60, required=True)
        self.add_item(self.champ)

    async def on_submit(self, interaction: discord.Interaction):
        m = self.manche
        uid = interaction.user.id
        if not m.ouvert or m.indice != self.indice_ouvert:
            await interaction.response.send_message("⌛ Trop tard, cet indice est terminé.", ephemeral=True)
            return
        if uid in m.trouve or uid in m.etat:
            await interaction.response.send_message("🔒 Tu as déjà répondu à cet indice.", ephemeral=True)
            return
        texte = self.champ.value
        if devine_nettoyer(texte) in DEVINE_AMBIGUS:
            await interaction.response.send_message("🤔 Trop vague : précise le nom (ou le prénom). Ta réponse n'est **pas** validée, tu peux réessayer.", ephemeral=True)
            return
        m.etat[uid] = "rep"
        if devine_est_bon(m.joueur, texte):
            m.trouve[uid] = m.indice
            await interaction.response.send_message(f"✅ **Bonne réponse !** Tu gagnes **{DEVINE_POINTS[m.indice]} pt(s)**. Chut, ne dis rien aux autres !", ephemeral=True)
        else:
            await interaction.response.send_message("❌ Raté... ta réponse est verrouillée pour cet indice. Tu pourras retenter au prochain.", ephemeral=True)
        m.verifier_fin()


class DevineView(View):
    def __init__(self, manche: DevineManche):
        super().__init__(timeout=None)
        self.manche = manche

    async def _verif(self, interaction: discord.Interaction) -> bool:
        m = self.manche
        if interaction.user.id not in m.joueurs:
            await interaction.response.send_message("⛔ Tu n'as pas rejoint cette partie.", ephemeral=True)
            return False
        if not m.ouvert:
            await interaction.response.send_message("⌛ Cet indice est terminé.", ephemeral=True)
            return False
        if interaction.user.id in m.trouve:
            await interaction.response.send_message("✅ Tu as déjà trouvé, attends les autres.", ephemeral=True)
            return False
        if interaction.user.id in m.etat:
            await interaction.response.send_message("🔒 Tu as déjà répondu à cet indice, ton choix est définitif.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Répondre", emoji="✍️", style=discord.ButtonStyle.primary)
    async def bouton_repondre(self, interaction: discord.Interaction, button):
        if await self._verif(interaction):
            await interaction.response.send_modal(DevineModal(self.manche))

    @discord.ui.button(label="Passer", emoji="⏭️", style=discord.ButtonStyle.secondary)
    async def bouton_passer(self, interaction: discord.Interaction, button):
        if not await self._verif(interaction):
            return
        self.manche.etat[interaction.user.id] = "passer"
        await interaction.response.send_message("⏭️ Tu passes pour cet indice (définitif).", ephemeral=True)
        self.manche.verifier_fin()


class DevineLobbyView(View):
    def __init__(self, lanceur_id: int):
        super().__init__(timeout=None)
        self.lanceur_id = lanceur_id
        self.joueurs = {lanceur_id}
        self.evt = asyncio.Event()

    @discord.ui.button(label="Je participe", emoji="🙋", style=discord.ButtonStyle.success)
    async def bouton_join(self, interaction: discord.Interaction, button):
        self.joueurs.add(interaction.user.id)
        await interaction.response.send_message("🙋 Tu es dans la partie !", ephemeral=True)

    @discord.ui.button(label="Lancer maintenant", emoji="▶️", style=discord.ButtonStyle.primary)
    async def bouton_go(self, interaction: discord.Interaction, button):
        if interaction.user.id != self.lanceur_id and not is_staff(interaction.user):
            await interaction.response.send_message("⛔ Seul le lanceur (ou un orga) peut lancer.", ephemeral=True)
            return
        self.evt.set()
        await interaction.response.send_message("▶️ C'est parti !", ephemeral=True)


def devine_texte_indices(joueur: dict, nb: int) -> str:
    return "\n\n".join(f"**Indice {i + 1}** *(vaut {DEVINE_POINTS[i]} pt{'s' if DEVINE_POINTS[i] > 1 else ''})* — {joueur['indices'][i]}" for i in range(nb))


@bot.tree.command(name="devine", description="🕵️ Devine le joueur : 4 indices (organisateurs uniquement)")
@app_commands.default_permissions(manage_messages=True)
@app_commands.guild_only()
@app_commands.describe(
    manches="Nombre de joueurs à deviner (défaut : 3)",
    temps="Secondes par indice (défaut : 15)"
)
async def slash_devine(
    interaction: discord.Interaction,
    manches: app_commands.Range[int, 1, 10] = 3,
    temps: app_commands.Range[int, 10, 90] = 15
):
    # Commande réservée aux orgas : aux autres on ne dévoile rien.
    if not is_staff(interaction.user):
        await interaction.response.send_message("⛔ Tu n'as pas la permission d'utiliser cette commande.", ephemeral=True)
        return
    if not await reserver_salon(interaction):
        return
    channel = interaction.channel
    scores = {}
    try:
        lobby = DevineLobbyView(interaction.user.id)
        await interaction.response.send_message(
            "🕵️ **DEVINE LE JOUEUR** — on raconte la carrière d'un joueur de foot **de façon détournée**.\n"
            f"• Je donne **4 indices, un par un** ({temps}s pour répondre à chacun). Clique sur **✍️ Répondre** (ta réponse reste privée) ou **⏭️ Passer**.\n"
            "• 🔒 **Une fois validée, ta réponse est définitive.** Si tout le monde a répondu ou passé, on passe tout de suite à l'indice suivant.\n"
            "• 🏆 Trouvé à l'indice 1 : **5 pts** · indice 2 : **3 pts** · indice 3 : **2 pts** · indice 4 : **1 pt**.\n"
            f"• {manches} joueur(s) à trouver.\n\n"
            "🙋 Clique sur **Je participe** (30 s). Le lanceur peut lancer plus tôt avec ▶️.", view=lobby)
        msg_lobby = await interaction.original_response()
        try:
            await asyncio.wait_for(lobby.evt.wait(), timeout=30)
        except asyncio.TimeoutError:
            pass
        try:
            await msg_lobby.edit(view=None)
        except discord.HTTPException:
            pass
        joueurs = set(lobby.joueurs)
        if len(joueurs) < 1:
            return
        await channel.send("🕵️ Partie lancée avec : " + ", ".join(f"<@{u}>" for u in joueurs))
        choisis = random.sample(DEVINE_JOUEURS, min(manches, len(DEVINE_JOUEURS)))
        for numero, joueur in enumerate(choisis, start=1):
            m = DevineManche(joueur, joueurs)
            await asyncio.sleep(3)
            for i in range(4):
                m.nouvel_indice(i)
                vue = DevineView(m)
                msg = await channel.send(embed=discord.Embed(
                    title=f"🕵️ Joueur {numero}/{len(choisis)} — indice {i + 1}/4",
                    description=devine_texte_indices(joueur, i + 1) + f"\n\n⏳ **{temps} secondes** pour répondre.",
                    color=discord.Color.blurple()), view=vue)
                try:
                    await asyncio.wait_for(m.evt.wait(), timeout=temps)
                except asyncio.TimeoutError:
                    pass
                m.ouvert = False
                try:
                    await msg.edit(view=None)
                except discord.HTTPException:
                    pass
                if all(u in m.trouve for u in m.joueurs):
                    break
            gagnants = []
            for uid, idx in sorted(m.trouve.items(), key=lambda x: x[1]):
                scores[uid] = scores.get(uid, 0) + DEVINE_POINTS[idx]
                gagnants.append(f"✅ <@{uid}> — indice {idx + 1} → **+{DEVINE_POINTS[idx]}**")
            rates = [f"❌ <@{u}>" for u in m.joueurs if u not in m.trouve]
            desc = f"C'était **{joueur['nom']}** !\n\n" + ("\n".join(gagnants) if gagnants else "*Personne n'a trouvé.*")
            if rates:
                desc += "\n\n" + " ".join(rates) + " : pas trouvé."
            desc += "\n\n**Classement :**\n" + format_scores(scores)
            await channel.send(embed=discord.Embed(title=f"🕵️ Joueur {numero}/{len(choisis)} — la réponse", description=desc, color=discord.Color.green()))
        await channel.send(embed=discord.Embed(title="🏆 Classement final — Devine le joueur", description=format_scores(scores), color=discord.Color.gold()))
    finally:
        parties_en_cours.discard(channel.id)
        parties_taches.pop(channel.id, None)


bot.run(TOKEN)
