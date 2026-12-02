from simple_pid import PID
from Mecanum_Module import Mecanum_Module

class DriveTrain:
    #DriveTrain Constants
    MAX_MOTOR_RPM = 400
    # [enable,forward,reverse,sensor A, sensor B]
    #FRONT LEFT 
    FRONT_LEFT_PINS = [12,5,6,2,3]
    #FRONT RIGHT 
    FRONT_RIGHT_PINS = [13,16,26,4,14]
    #REAR LEFT
    REAR_LEFT_PINS = [19,23,24,15,17]
    #REAR RIGHT
    REAR_RIGHT_PINS = [18,25,11,27,22]

    #PID
    __pid = PID(0,0,0, setpoint=0, sample_time=None, output_limits=(-1, 1))

    def __init__(self):
        self.__frontLeftModule = Mecanum_Module(self.FRONT_LEFT_PINS[0],self.FRONT_LEFT_PINS[1],self.FRONT_LEFT_PINS[2],self.FRONT_LEFT_PINS[3],self.FRONT_LEFT_PINS[4],self.MAX_MOTOR_RPM,self.__pid)
        self.__frontRightModule = Mecanum_Module(self.FRONT_RIGHT_PINS[0],self.FRONT_RIGHT_PINS[1],self.FRONT_RIGHT_PINS[2],self.FRONT_RIGHT_PINS[3],self.FRONT_RIGHT_PINS[4],self.MAX_MOTOR_RPM,self.__pid)
        self.__rearLeftModule = Mecanum_Module(self.REAR_LEFT_PINS[0],self.REAR_LEFT_PINS[1],self.REAR_LEFT_PINS[2],self.REAR_LEFT_PINS[3],self.REAR_LEFT_PINS[4],self.__pid)
        self.__rearRightModule = Mecanum_Module(self.REAR_RIGHT_PINS[0],self.REAR_RIGHT_PINS[1],self.REAR_RIGHT_PINS[2],self.REAR_RIGHT_PINS[3],self.REAR_RIGHT_PINS[4],self.MAX_MOTOR_RPM,self.__pid)

    #Normalized Values
    def drive(self,forward,strafe,rotation):
        forward = min(1,max(-1,forward))
        strafe = min(1,max(-1,strafe))
        rotation = min(1,max(-1,rotation))

        FL_Speed = forward + strafe + rotation
        FR_Speed = forward - strafe - rotation
        RL_Speed = forward - strafe + rotation
        RR_Speed = forward + strafe - rotation

        maxSpeed = max(FL_Speed,FR_Speed,RL_Speed,RR_Speed)

        if maxSpeed > 1:
            FL_Speed /= maxSpeed
            FR_Speed /= maxSpeed
            RL_Speed /= maxSpeed
            RR_Speed /= maxSpeed

        self.__frontLeftModule.set_target_rpm(FL_Speed)
        self.__frontRightModule.set_target_rpm(FR_Speed)
        self.__rearLeftModule.set_target_rpm(RL_Speed)
        self.__rearRightModule.set_target_rpm(RR_Speed)

    #call 50 times per second
    def update(self):
        self.__frontLeftModule.update()
        self.__frontRightModule.update()
        self.__rearLeftModule.update()
        self.__rearRightModule.update()

    @property
    def FL(self):
        return self.__frontLeftModule
    @property
    def FR(self):
        return self.__frontRightModule
    @property
    def RL(self):
        return self.__rearLeftModule
    @property
    def RR(self):
        return self.__rearRightModule
    

    