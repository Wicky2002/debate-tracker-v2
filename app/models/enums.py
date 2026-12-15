from enum import Enum


class Side(str, Enum):
    PROP = "prop"
    OPP = "opp"


class SpeakerPosition(int, Enum):
    FIRST = 1
    SECOND = 2
    THIRD = 3
    REPLY = 4


class UserRole(str, Enum):
    BOARD = "board"
    VOLUNTEER = "volunteer"


class InstitutionKind(str, Enum):
    SCHOOL = "school"
    UNIVERSITY = "university"
    OTHER = "other"


class ContactRole(str, Enum):
    TEACHER_IN_CHARGE = "teacher_in_charge"
    COACH = "coach"
    POINT_OF_CONTACT = "point_of_contact"
    PRINCIPAL = "principal"
    # A student representative: debating captain, society president, etc. The exact
    # position goes in SchoolContact.title.
    STUDENT = "student"
    OTHER = "other"


class FeedbackSentiment(str, Enum):
    POSITIVE = "positive"
    NEUTRAL = "neutral"
    NEGATIVE = "negative"


class FeedbackStatus(str, Enum):
    OPEN = "open"
    ADDRESSED = "addressed"


class LeadChannel(str, Enum):
    EMAIL = "email"
    PHONE = "phone"
    SOCIAL_MEDIA = "social_media"
    EVENT = "event"
    REFERRAL = "referral"
    OTHER = "other"


class LeadStatus(str, Enum):
    NEW = "new"
    IN_PROGRESS = "in_progress"
    JOINED = "joined"
    DECLINED = "declined"
    NO_RESPONSE = "no_response"


class PersonKind(str, Enum):
    BOARD = "board"
    VOLUNTEER = "volunteer"
    STAFF = "staff"
    OTHER = "other"


class AccountKind(str, Enum):
    BANK = "bank"
    CASH = "cash"
    MOBILE_WALLET = "mobile_wallet"
    OTHER = "other"


class TransactionKind(str, Enum):
    INCOME = "income"
    EXPENSE = "expense"
    TRANSFER = "transfer"


class PaymentMethod(str, Enum):
    BANK_TRANSFER = "bank_transfer"
    CASH = "cash"
    CARD = "card"
    CHEQUE = "cheque"
    ONLINE = "online"
    OTHER = "other"


class ReimbursementStatus(str, Enum):
    NONE = "none"
    # Someone paid out of their own pocket and the DC hasn't paid them back yet.
    PENDING = "pending"
    REIMBURSED = "reimbursed"


class BillingCycle(str, Enum):
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    YEARLY = "yearly"


class SquadKind(str, Enum):
    NATIONAL = "national"
    DEVELOPMENT = "development"


class SquadRole(str, Enum):
    CAPTAIN = "captain"
    MEMBER = "member"
    RESERVE = "reserve"


class TripStatus(str, Enum):
    PLANNING = "planning"
    CONFIRMED = "confirmed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class TripCostCategory(str, Enum):
    FLIGHTS = "flights"
    VISA = "visa"
    ACCOMMODATION = "accommodation"
    REGISTRATION = "registration"
    FOOD = "food"
    LOCAL_TRANSPORT = "local_transport"
    INSURANCE = "insurance"
    OTHER = "other"


class TaskStatus(str, Enum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    CANCELLED = "cancelled"


class TaskPriority(str, Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


class WorkshopStatus(str, Enum):
    PLANNED = "planned"
    HELD = "held"
    CANCELLED = "cancelled"


class WorkshopMode(str, Enum):
    IN_PERSON = "in_person"
    ONLINE = "online"
    HYBRID = "hybrid"


class JudgeLevel(str, Enum):
    TRAINEE = "trainee"
    PANELLIST = "panellist"
    CHAIR = "chair"
    ADJUDICATION_CORE = "adjudication_core"
    CHIEF_ADJUDICATOR = "chief_adjudicator"


class AffiliationRole(str, Enum):
    STUDENT = "student"
    ALUMNUS = "alumnus"
    COACH = "coach"
    TEACHER = "teacher"
    OTHER = "other"


class LeagueFinish(str, Enum):
    """How far a school's best team went, for league points. Octo includes partial octos and
    double octo partial double octos."""

    CHAMPION = "champion"
    FINALIST = "finalist"
    SEMI = "semi"
    QUARTER = "quarter"
    OCTO = "octo"
    DOUBLE_OCTO = "double_octo"


class DebateFormat(str, Enum):
    """A tournament's format. Two-team (Asian / Australs / WSDC) debates live in `Debate`; BP
    (British Parliamentary, four teams) debates in `BPDebate`. Everything above the debate
    (tournament, rounds, teams, people, schools) is shared."""

    TWO_TEAM = "two_team"
    BP = "bp"


class BPSide(str, Enum):
    OG = "og"
    OO = "oo"
    CG = "cg"
    CO = "co"


class BPPosition(int, Enum):
    FIRST = 1
    SECOND = 2
